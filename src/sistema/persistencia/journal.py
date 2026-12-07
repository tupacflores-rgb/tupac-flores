"""Journal local en disco (JSON por línea, con fsync).

Es el respaldo cuando PostgreSQL no responde: lo que importa (una nota recibida, la intención de publicar una
alerta) se anota acá antes de seguir, y se importa a la base al recuperarla. Vive en un volumen del agente.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

log = logging.getLogger("sistema.journal")


class Journal:
    def __init__(self, carpeta: str | Path):
        self.carpeta = Path(carpeta)
        self.ruta = self.carpeta / "journal.jsonl"
        self._lock = threading.Lock()
        self._consumo_lock = threading.Lock()

    def agregar(self, tipo: str, datos: dict) -> None:
        linea = json.dumps({"tipo": tipo, "datos": datos}, ensure_ascii=False, default=str)
        with self._lock:
            self.carpeta.mkdir(parents=True, exist_ok=True)
            with open(self.ruta, "a", encoding="utf-8") as f:
                f.write(linea + "\n")
                f.flush()
                os.fsync(f.fileno())

    def leer(self, tipo: str | None = None) -> list[dict]:
        with self._lock:
            if not self.ruta.exists():
                return []
            registros = []
            for n, linea in enumerate(self.ruta.read_text(encoding="utf-8").splitlines(), 1):
                try:
                    r = json.loads(linea)
                except json.JSONDecodeError:
                    log.warning("línea %d del journal ilegible (escritura cortada); se ignora", n)
                    continue
                if tipo is None or r.get("tipo") == tipo:
                    registros.append(r)
            return registros

    def extraer(self, tipos: set[str]) -> list[dict]:
        """Saca del journal (de forma atómica respecto de `agregar`) los registros de esos tipos y los
        devuelve. Si el destino falla, quien los extrajo los vuelve a `agregar`."""
        with self._consumo_lock, self._lock:
            if not self.ruta.exists():
                return []
            extraidos: list[dict[str, Any]] = []
            restantes: list[dict[str, Any]] = []
            for linea in self.ruta.read_text(encoding="utf-8").splitlines():
                try:
                    r = json.loads(linea)
                except json.JSONDecodeError:
                    continue  # escritura cortada por un apagón: se descarta
                (extraidos if r.get("tipo") in tipos else restantes).append(r)
            if not extraidos:
                return []
            tmp = self.ruta.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                for r in restantes:
                    f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.ruta)
            return extraidos

    def _reescribir_unlocked(self, registros: list[dict[str, Any]]) -> None:
        tmp = self.ruta.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            for r in registros:
                f.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.ruta)

    def _leer_todos_unlocked(self) -> list[dict[str, Any]]:
        if not self.ruta.exists():
            return []
        todos: list[dict[str, Any]] = []
        for linea in self.ruta.read_text(encoding="utf-8").splitlines():
            try:
                todos.append(json.loads(linea))
            except json.JSONDecodeError:
                continue
        return todos

    def procesar(self, tipos: set[str], fn: Callable[[dict[str, Any]], None]) -> int:
        """Procesa registros de `tipos` manteniendo durabilidad ante cortes de luz.

        Solo elimina del archivo en disco los registros que `fn` procesó con éxito; si `fn`
        levanta una excepción o el proceso muere en medio, los pendientes nunca se pierden.
        """
        with self._consumo_lock:
            with self._lock:
                todos = self._leer_todos_unlocked()
                objetivos = [(idx, r) for idx, r in enumerate(todos) if r.get("tipo") in tipos]
                if not objetivos:
                    return 0

            confirmados: set[int] = set()
            for idx, registro in objetivos:
                try:
                    fn(registro)
                except Exception:
                    break
                confirmados.add(idx)

            if not confirmados:
                return 0

            with self._lock:
                actuales = self._leer_todos_unlocked()
                if not actuales:
                    return len(confirmados)
                # Solo se pudo haber hecho append durante `fn`; los índices < len(todos) son estables.
                restantes = [r for idx, r in enumerate(actuales) if idx not in confirmados]
                self._reescribir_unlocked(restantes)
            return len(confirmados)
