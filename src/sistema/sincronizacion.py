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
        max_intentos: int = 5,
    ):
        self._estado = estado
        self._base = base
        self._procesador = procesador
        self._max_intentos = max(1, int(max_intentos))
        self._pendientes_memoria: OrderedDict[str, dict] = OrderedDict()
        self._intentos_memoria: dict[str, int] = {}
        self._lock = threading.Lock()
        self._drenaje_lock = threading.Lock()

    def asignar_procesador(self, procesador: Callable[[dict], bool] | None) -> None:
        with self._lock:
            self._procesador = procesador

    def _base_lista(self) -> AlmacenSincronizacion | None:
        if self._base is None:
            return None
        lista = getattr(self._base, "lista", None)
        if lista is not None and not lista.is_set():
            return None
        return self._base

    def _volcar_memoria_a_base(self) -> None:
        base = self._base_lista()
        if not self._pendientes_memoria or base is None:
            return
        for clave in list(self._pendientes_memoria):
            item = self._pendientes_memoria[clave]
            try:
                base.encolar_sincronizacion(clave, item["tipo"], item["payload"])
            except Exception as exc:
                log.warning("no se pudo volcar pendiente %s a postgres: %s", clave, exc)
                return
            self._pendientes_memoria.pop(clave, None)

    def _contar_total_unlocked(self) -> int:
        en_base = 0
        base = self._base_lista()
        if base is not None:
            try:
                en_base = base.contar_pendientes_sincronizacion()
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
                base = self._base_lista()
                if base is not None:
                    try:
                        base.encolar_sincronizacion(clave, tipo, datos)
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
        with self._lock:
            procesador = self._procesador
        if procesador is None:
            return True
        return bool(procesador(item))

    def _registrar_error_item(self, base: AlmacenSincronizacion, item_id: int, mensaje: str) -> None:
        try:
            base.registrar_error_sincronizacion(item_id, mensaje)
        except Exception as exc:
            log.warning("no se pudo registrar error de sincronización para id=%s: %s", item_id, exc)

    def _marcar_fallida_item(self, base: AlmacenSincronizacion, item_id: int, mensaje: str) -> bool:
        fn = getattr(base, "marcar_sincronizacion_fallida", None)
        if fn is None:
            self._registrar_error_item(base, item_id, mensaje)
            return False
        try:
            fn(item_id, mensaje)
            return True
        except Exception as exc:
            log.warning("no se pudo marcar fallida la sincronización id=%s: %s", item_id, exc)
            return False

    def _procesar_item_base(self, base: AlmacenSincronizacion, item: dict) -> tuple[bool, bool]:
        """Devuelve `(continuar_drenaje, contabilizar_procesado)`."""
        intentos_previos = int(item.get("intentos", 0))
        try:
            ok = self._ejecutar_item(item)
        except Exception as exc:
            msg = str(exc)
            if intentos_previos + 1 >= self._max_intentos and self._marcar_fallida_item(
                base, item["id"], msg
            ):
                log.error(
                    "ítem FIFO %s pasado a estado fallida tras %d intentos (%s)",
                    item.get("clave"),
                    intentos_previos + 1,
                    msg,
                )
                return True, False
            self._registrar_error_item(base, item["id"], msg)
            log.warning("error sincronizando ítem FIFO %s: %s", item.get("clave"), exc)
            return False, False
        if not ok:
            if intentos_previos + 1 >= self._max_intentos and self._marcar_fallida_item(
                base, item["id"], "max_intentos_agotados"
            ):
                log.error(
                    "ítem FIFO %s pasado a estado fallida tras %d reintentos",
                    item.get("clave"),
                    intentos_previos + 1,
                )
                return True, False
            if self._procesador is not None:
                self._registrar_error_item(base, item["id"], "procesador_reintentar")
            return False, False
        try:
            base.marcar_sincronizada(item["id"])
        except Exception as exc:
            log.warning("no se pudo marcar sincronizada %s: %s", item.get("clave"), exc)
            return False, False
        return True, True

    def _drenar_base(self, base: AlmacenSincronizacion) -> tuple[int, bool]:
        procesados = 0
        while self._estado.enlace_ok:
            try:
                lote = base.pendientes_sincronizacion(limite=100)
            except Exception as exc:
                log.warning("error al leer pendientes de sincronización: %s", exc)
                return procesados, True
            if not lote:
                return procesados, False
            for item in lote:
                if not self._estado.enlace_ok:
                    return procesados, True
                continuar, contado = self._procesar_item_base(base, item)
                if not continuar:
                    return procesados, True
                if contado:
                    procesados += 1
        return procesados, True

    def _drenar_memoria(self) -> int:
        procesados = 0
        while self._estado.enlace_ok:
            with self._lock:
                if not self._pendientes_memoria:
                    break
                clave = next(iter(self._pendientes_memoria))
                item = dict(self._pendientes_memoria[clave])
            try:
                ok = self._ejecutar_item(item)
            except Exception as exc:
                log.warning("error sincronizando ítem en memoria %s: %s", clave, exc)
                ok = False
            with self._lock:
                if ok:
                    self._pendientes_memoria.pop(clave, None)
                    self._intentos_memoria.pop(clave, None)
                    procesados += 1
                    continue
                intentos = self._intentos_memoria.get(clave, 0) + 1
                self._intentos_memoria[clave] = intentos
                if intentos >= self._max_intentos:
                    log.error("ítem en memoria %s descartado tras %d intentos", clave, intentos)
                    self._pendientes_memoria.pop(clave, None)
                    self._intentos_memoria.pop(clave, None)
                    continue
                break
        return procesados

    def sincronizar(self) -> int:
        """Con enlace arriba, drena la cola en estricto orden FIFO sin bloquear `registrar()`."""
        with self._drenaje_lock:
            with self._lock:
                self._volcar_memoria_a_base()
                if not self._estado.enlace_ok:
                    self._estado.pendientes = self._contar_total_unlocked()
                    return 0
                base = self._base_lista()

            procesados = 0
            freno_por_error = False
            if base is not None:
                procesados, freno_por_error = self._drenar_base(base)
            if not freno_por_error and self._estado.enlace_ok:
                procesados += self._drenar_memoria()
            with self._lock:
                self._estado.pendientes = self._contar_total_unlocked()

        if procesados:
            log.info("enlace restablecido: %d ítems sincronizados en orden FIFO", procesados)
        return procesados

    def correr(self, parar: threading.Event) -> None:
        self.recuperar_pendientes()
        while not parar.is_set():
            self.sincronizar()
            parar.wait(2.0)
