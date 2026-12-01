"""Cola persistida FIFO para operaciones pendientes de sincronizar con la nube.

La planta trabaja sin enlace (ASR, parser, detección S1–S4, reglas y parte son locales). Lo que ocurre
mientras el enlace está caído queda en `cola_sincronizacion` (PostgreSQL) en estricto orden FIFO e
idempotente, sobreviviendo a cortes de luz (`sin-luz`), y se informa en el latido (`pendientes_sincronizar`).
Al volver el enlace, los ítems se procesan en orden hasta llevar `pendientes_sincronizar` a 0.
"""

from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from collections.abc import Callable
from typing import Protocol

from .estado import EstadoCompartido

log = logging.getLogger("sistema.sync")


class AlmacenSincronizacion(Protocol):
    def encolar_sincronizacion(self, clave: str, tipo: str, payload: dict | None = None) -> bool: ...
    def pendientes_sincronizacion(self, limite: int = 100) -> list[dict]: ...
    def contar_pendientes_sincronizacion(self) -> int: ...
    def marcar_sincronizada(self, item_id: int) -> None: ...
    def registrar_error_sincronizacion(self, item_id: int, error: str) -> None: ...


class Sincronizacion:
    def __init__(
        self,
        estado: EstadoCompartido,
        base: AlmacenSincronizacion | None = None,
        procesador: Callable[[dict], bool] | None = None,
    ):
        self._estado = estado
        self._base = base
        self._procesador = procesador
        self._pendientes_memoria: OrderedDict[str, dict] = OrderedDict()
        self._lock = threading.Lock()

    def _base_disponible(self) -> bool:
        if self._base is None:
            return False
        lista = getattr(self._base, "lista", None)
        return True if lista is None else bool(lista.is_set())

    def _volcar_memoria_a_base(self) -> None:
        if not self._pendientes_memoria or not self._base_disponible():
            return
        for clave in list(self._pendientes_memoria):
            item = self._pendientes_memoria[clave]
            try:
                assert self._base is not None
                self._base.encolar_sincronizacion(clave, item["tipo"], item["payload"])
            except Exception as exc:
                log.warning("no se pudo volcar pendiente %s a postgres: %s", clave, exc)
                return
            self._pendientes_memoria.pop(clave, None)

    def _contar_total_unlocked(self) -> int:
        en_base = 0
        if self._base_disponible():
            try:
                assert self._base is not None
                en_base = self._base.contar_pendientes_sincronizacion()
            except Exception as exc:
                log.warning("no se pudo contar cola de sincronización: %s", exc)
        return en_base + len(self._pendientes_memoria)

    def registrar(self, clave: str, tipo: str = "nota", payload: dict | None = None) -> None:
        """Registra una tarea o parte procesado; si no hay enlace, lo encola en orden FIFO."""
        datos = payload or {}
        with self._lock:
            self._volcar_memoria_a_base()
            if not self._estado.enlace_ok:
                encolado_en_base = False
                if self._base_disponible():
                    try:
                        assert self._base is not None
                        self._base.encolar_sincronizacion(clave, tipo, datos)
                        encolado_en_base = True
                    except Exception as exc:
                        log.warning("base no disponible al encolar sincronización %s (%s)", clave, exc)
                if not encolado_en_base and clave not in self._pendientes_memoria:
                    self._pendientes_memoria[clave] = {"clave": clave, "tipo": tipo, "payload": datos}
            self._estado.pendientes = self._contar_total_unlocked()

    def recuperar_pendientes(self) -> int:
        """Recarga la cantidad pendiente desde PostgreSQL (útil tras un reinicio / corte de luz)."""
        with self._lock:
            self._volcar_memoria_a_base()
            total = self._contar_total_unlocked()
            self._estado.pendientes = total
        if total:
            log.info("sincronización: %d ítems pendientes recuperados de disco/DB", total)
        return total

    def _ejecutar_item(self, item: dict) -> bool:
        if self._procesador is None:
            return True
        return bool(self._procesador(item))

    def sincronizar(self) -> int:
        """Con enlace arriba, drena la cola en estricto orden FIFO. Devuelve cuántos ítems procesó."""
        with self._lock:
            self._volcar_memoria_a_base()
            if not self._estado.enlace_ok:
                self._estado.pendientes = self._contar_total_unlocked()
                return 0

            procesados = 0
            freno_por_error = False

            if self._base_disponible():
                assert self._base is not None
                while not freno_por_error and self._estado.enlace_ok:
                    try:
                        lote = self._base.pendientes_sincronizacion(limite=100)
                    except Exception as exc:
                        log.warning("error al leer pendientes de sincronización: %s", exc)
                        break
                    if not lote:
                        break
                    for item in lote:
                        if not self._estado.enlace_ok:
                            freno_por_error = True
                            break
                        try:
                            ok = self._ejecutar_item(item)
                        except Exception as exc:
                            ok = False
                            try:
                                self._base.registrar_error_sincronizacion(item["id"], str(exc))
                            except Exception:
                                pass
                            log.warning("error sincronizando ítem FIFO %s: %s", item.get("clave"), exc)
                        if not ok:
                            if self._procesador is not None:
                                try:
                                    self._base.registrar_error_sincronizacion(
                                        item["id"], "procesador_reintentar"
                                    )
                                except Exception:
                                    pass
                            freno_por_error = True
                            break
                        try:
                            self._base.marcar_sincronizada(item["id"])
                            procesados += 1
                        except Exception as exc:
                            log.warning("no se pudo marcar sincronizada %s: %s", item.get("clave"), exc)
                            freno_por_error = True
                            break

            if not freno_por_error and self._estado.enlace_ok:
                for clave in list(self._pendientes_memoria):
                    item = self._pendientes_memoria[clave]
                    try:
                        ok = self._ejecutar_item(item)
                    except Exception as exc:
                        log.warning("error sincronizando ítem en memoria %s: %s", clave, exc)
                        break
                    if not ok:
                        break
                    self._pendientes_memoria.pop(clave, None)
                    procesados += 1

            self._estado.pendientes = self._contar_total_unlocked()

        if procesados:
            log.info("enlace restablecido: %d ítems sincronizados en orden FIFO", procesados)
        return procesados

    def correr(self, parar: threading.Event) -> None:
        self.recuperar_pendientes()
        while not parar.is_set():
            self.sincronizar()
            parar.wait(2.0)
