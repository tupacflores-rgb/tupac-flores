"""Sonda del enlace con la nube con backoff acotado y circuit breaker.

Se abre una conexión al proxy `enlace:3128` y se pide un CONNECT. Con el enlace arriba el proxy responde
(200, o 502 si no alcanza el destino); con el enlace caído corta la conexión sin responder nada.
"""

from __future__ import annotations

import logging
import socket
import time
from collections.abc import Callable

from .resiliencia import CircuitBreaker, calcular_backoff_s

log = logging.getLogger("sistema.enlace")


def enlace_arriba(proxy: str, destino: str, timeout_s: float = 3.0) -> bool:
    host, sep, puerto = proxy.rpartition(":")
    if not sep or not host or not puerto:
        return False
    try:
        puerto_int = int(puerto)
        with socket.create_connection((host, puerto_int), timeout=timeout_s) as s:
            s.settimeout(timeout_s)
            s.sendall(f"CONNECT {destino} HTTP/1.1\r\nHost: {destino}\r\n\r\n".encode())
            respuesta = s.recv(64)
    except (OSError, ValueError):
        return False
    return respuesta.startswith(b"HTTP/")


class MonitorEnlace:
    """Gestiona sondeo del proxy con backoff exponencial acotado y circuit breaker."""

    def __init__(
        self,
        proxy: str,
        destino: str,
        *,
        intervalo_ok_s: float = 3.0,
        backoff_base_s: float = 2.0,
        backoff_max_s: float = 6.0,
        sondeo: Callable[[str, str], bool] = enlace_arriba,
        reloj: Callable[[], float] = time.monotonic,
    ):
        self._proxy = proxy
        self._destino = destino
        self._intervalo_ok_s = intervalo_ok_s
        self._backoff_base_s = backoff_base_s
        self._backoff_max_s = backoff_max_s
        self._sondeo = sondeo
        self.fallos_consecutivos = 0
        self.breaker = CircuitBreaker(umbral_fallos=2, ventana_enfriamiento_s=backoff_max_s, reloj=reloj)

    def verificar(self) -> tuple[bool, float]:
        """Sondea el enlace y devuelve `(enlace_ok, espera_recomendada_s)`."""
        ok = self._sondeo(self._proxy, self._destino)
        if ok:
            self.fallos_consecutivos = 0
            self.breaker.registrar_exito()
            return True, self._intervalo_ok_s
        self.fallos_consecutivos += 1
        self.breaker.registrar_fallo()
        espera = calcular_backoff_s(
            self.fallos_consecutivos,
            base_s=self._backoff_base_s,
            maximo_s=self._backoff_max_s,
        )
        return False, espera
