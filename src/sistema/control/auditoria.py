"""Registro persistido y consultable de cada decisión de modelos, tools, tokens, costo y tiempo."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import threading
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Protocol, cast

import psycopg

from .costos import calcular_costo_usd

log = logging.getLogger("sistema.auditoria")


class AlmacenDecisiones(Protocol):
    def registrar_decision(self, d: dict) -> None: ...
    def consultar_decisiones(
        self, correlation_id: str | None = None, tarea: str | None = None, limite: int = 100
    ) -> list[dict]: ...
    def resumen_costos_decisiones(self) -> dict: ...


@dataclass
class RegistroPasoDecision:
    correlation_id: str
    tarea: str
    destino: str
    modelo: str
    tools: list[dict[str, object]] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    tokens_cached: int = 0
    costo_usd: float | None = None
    ms: int = 0
    cache_hit: bool = False
    resultado: dict[str, object] = field(default_factory=dict)
    ts: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def __post_init__(self) -> None:
        if self.costo_usd is None:
            self.costo_usd = calcular_costo_usd(
                self.modelo, self.tokens_in, self.tokens_out, self.tokens_cached
            )

    def a_dict(self) -> dict[str, object]:
        return asdict(self)


class RegistroDecisiones:
    """Acumula en memoria acotada y persiste en PostgreSQL cada decisión para auditoría y costos."""

    def __init__(self, base: AlmacenDecisiones | None = None, max_filas: int = 2000):
        self._base = base
        self._lock = threading.Lock()
        self.filas: deque[RegistroPasoDecision] = deque(maxlen=max(10, int(max_filas)))

    def registrar(
        self,
        correlation_id: str,
        tarea: str,
        destino: str,
        modelo: str,
        *,
        tools: list[dict[str, object]] | None = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
        tokens_cached: int = 0,
        costo_usd: float | None = None,
        ms: int = 0,
        cache_hit: bool = False,
        resultado: dict[str, object] | None = None,
    ) -> RegistroPasoDecision:
        paso = RegistroPasoDecision(
            correlation_id=correlation_id,
            tarea=tarea,
            destino=destino,
            modelo=modelo,
            tools=list(tools or []),
            tokens_in=int(tokens_in),
            tokens_out=int(tokens_out),
            tokens_cached=int(tokens_cached),
            costo_usd=costo_usd,
            ms=int(ms),
            cache_hit=bool(cache_hit),
            resultado=dict(resultado or {}),
        )
        with self._lock:
            self.filas.append(paso)
        if self._base is not None:
            lista = getattr(self._base, "lista", None)
            if lista is None or lista.is_set():
                try:
                    self._base.registrar_decision(paso.a_dict())
                except (psycopg.Error, OSError, ValueError) as exc:
                    log.warning("no se pudo persistir decisión %s/%s: %s", correlation_id, tarea, exc)
        return paso

    def consultar(
        self,
        correlation_id: str | None = None,
        tarea: str | None = None,
        limite: int = 100,
    ) -> list[dict]:
        if self._base is not None:
            lista = getattr(self._base, "lista", None)
            if lista is None or lista.is_set():
                try:
                    return self._base.consultar_decisiones(
                        correlation_id=correlation_id, tarea=tarea, limite=limite
                    )
                except (psycopg.Error, OSError, ValueError) as exc:
                    log.warning("error consultando registro_decision en DB: %s", exc)
        with self._lock:
            filtradas = [
                f.a_dict()
                for f in reversed(self.filas)
                if (correlation_id is None or f.correlation_id == correlation_id)
                and (tarea is None or f.tarea == tarea)
            ]
        return filtradas[:limite]

    def resumen_costos(self) -> dict:
        if self._base is not None:
            lista = getattr(self._base, "lista", None)
            if lista is None or lista.is_set():
                try:
                    return self._base.resumen_costos_decisiones()
                except (psycopg.Error, OSError, ValueError) as exc:
                    log.warning("error consultando resumen de costos en DB: %s", exc)
        with self._lock:
            filas = list(self.filas)
        grupos: dict[tuple[str, str], dict] = {}
        for f in filas:
            clave = (f.tarea, f.modelo)
            g = grupos.setdefault(
                clave,
                {
                    "tarea": f.tarea,
                    "modelo": f.modelo,
                    "llamadas": 0,
                    "tokens_in": 0,
                    "tokens_out": 0,
                    "tokens_cached": 0,
                    "costo_usd": 0.0,
                    "cache_hits": 0,
                },
            )
            g["llamadas"] += 1
            g["tokens_in"] += f.tokens_in
            g["tokens_out"] += f.tokens_out
            g["tokens_cached"] += f.tokens_cached
            g["costo_usd"] = round(g["costo_usd"] + float(f.costo_usd or 0.0), 8)
            g["cache_hits"] += int(f.cache_hit)
        lista_grupos = sorted(grupos.values(), key=lambda x: (x["tarea"], x["modelo"]))
        return {
            "llamadas": len(filas),
            "tokens_in": sum(f.tokens_in for f in filas),
            "tokens_out": sum(f.tokens_out for f in filas),
            "tokens_cached": sum(f.tokens_cached for f in filas),
            "costo_usd": round(sum(float(f.costo_usd or 0.0) for f in filas), 8),
            "cache_hits": sum(1 for f in filas if f.cache_hit),
            "por_tarea_modelo": lista_grupos,
        }


def _formatear_versiones(en_json: bool) -> str:
    from ..versionado import resumen_versiones

    versiones = resumen_versiones()
    if en_json:
        return json.dumps(versiones, ensure_ascii=False, indent=2)
    prompts = cast(dict[str, dict[str, str]], versiones["prompts"])
    modelos = cast(dict[str, dict[str, str]], versiones["modelos"])
    lineas = ["Prompts versionados:"]
    for p in prompts.values():
        lineas.append(f"  - {p['nombre']} v{p['version']} (sha256:{p['sha256']})")
    lineas.append("Modelos configurados:")
    for m in modelos.values():
        lineas.append(f"  - [{m['tarea']}] {m['modelo']} ({m['version']})")
    return "\n".join(lineas)


def _formatear_resumen_costos(datos: dict, en_json: bool) -> str:
    if en_json:
        return json.dumps(datos, ensure_ascii=False, indent=2)
    lineas = [
        f"Llamadas: {datos['llamadas']} | Tokens in/out/cached: "
        f"{datos['tokens_in']}/{datos['tokens_out']}/{datos['tokens_cached']} | "
        f"Costo USD: {datos['costo_usd']:.6f} | Cache hits: {datos['cache_hits']}"
    ]
    for g in datos.get("por_tarea_modelo", []):
        lineas.append(
            f"  - {g['tarea']} ({g['modelo']}): n={g['llamadas']}, "
            f"in={g['tokens_in']}, out={g['tokens_out']}, costo=${g['costo_usd']:.6f}"
        )
    return "\n".join(lineas)


def ejecutar_cli(argv: list[str] | None = None, base=None) -> str:
    parser = argparse.ArgumentParser(description="Consulta de decisiones y costos del sistema")
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL", ""))
    parser.add_argument("--nota", help="Filtra por correlation_id de nota (ej. NOTA-00001)")
    parser.add_argument("--orden", help="Filtra por correlation_id de orden (ej. OT-EV-1)")
    parser.add_argument("--tarea", help="Filtra por tipo de tarea")
    parser.add_argument("--ultimas", type=int, default=50, help="Límite de filas a devolver")
    parser.add_argument("--resumen-costos", action="store_true", help="Muestra resumen agregado de costos")
    parser.add_argument("--versiones", action="store_true", help="Muestra versiones de prompts y modelos")
    parser.add_argument("--json", action="store_true", dest="en_json", help="Salida JSON")
    args = parser.parse_args(argv)

    if args.versiones:
        return _formatear_versiones(args.en_json)

    base_propia = False
    if base is None:
        from ..config import Config
        from ..persistencia.base import Base

        url = args.database_url or Config.desde_entorno().database_url
        base = Base(url)
        base.lista.set()
        base_propia = True
    try:
        registro = RegistroDecisiones(base)
        correlation_id = args.orden or args.nota

        if args.resumen_costos:
            datos = registro.resumen_costos()
            if not isinstance(datos, dict):
                raise TypeError("resumen_costos debe devolver un diccionario")
            return _formatear_resumen_costos(datos, args.en_json)

        filas = registro.consultar(correlation_id=correlation_id, tarea=args.tarea, limite=args.ultimas)
        if args.en_json:
            return json.dumps(filas, ensure_ascii=False, indent=2)
        if not filas:
            return "Sin decisiones registradas."
        return "\n".join(
            f"[{f['ts']}] {f['correlation_id']} | {f['tarea']} | {f['destino']} | {f['modelo']} | "
            f"tools={len(f['tools'])} | tok={f['tokens_in']}+{f['tokens_out']} | "
            f"${f['costo_usd']:.6f} | {f['ms']} ms | cache={f['cache_hit']}"
            for f in filas
        )
    finally:
        if base_propia and hasattr(base, "cerrar"):
            base.cerrar()


def main() -> None:
    salida = ejecutar_cli(sys.argv[1:])
    print(salida)


if __name__ == "__main__":
    main()
