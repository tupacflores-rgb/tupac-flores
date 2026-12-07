"""Primitivas de confiabilidad para el enlace y servicios de nube: backoff exponencial y circuit breaker."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Literal

EstadoCircuito = Literal["cerrado", "abierto", "semi_abierto"]


def calcular_backoff_s(
    intento: int,
    base_s: float = 1.0,
    maximo_s: float = 15.0,
    jitter: float = 0.0,
) -> float:
    """Backoff exponencial acotado (`base_s * 2**(intento-1) + jitter`, con tope `maximo_s`)."""
    n = max(1, int(intento))
    espera = min(maximo_s, max(0.0, base_s) * (2 ** (n - 1)))
    return round(min(maximo_s, espera + max(0.0, jitter)), 3)


class CircuitBreaker:
    """Disyuntor thread-safe (cerrado -> abierto -> semi_abierto) para evitar esperas en cascada."""

    def __init__(
        self,
        umbral_fallos: int = 3,
        ventana_enfriamiento_s: float = 30.0,
        reloj: Callable[[], float] = time.monotonic,
        sonda_timeout_s: float = 60.0,
    ):
        self._umbral = max(1, int(umbral_fallos))
        self._ventana_s = max(0.1, float(ventana_enfriamiento_s))
        self._sonda_timeout_s = max(1.0, float(sonda_timeout_s))
        self._reloj = reloj
        self._lock = threading.Lock()
        self._estado: EstadoCircuito = "cerrado"
        self._fallos_consecutivos = 0
        self._abierto_desde = 0.0
        self._aperturas = 0
        self._rechazos = 0
        self._sonda_en_curso = False
        self._sonda_desde = 0.0

    def estado(self) -> EstadoCircuito:
        with self._lock:
            if self._estado == "abierto" and (self._reloj() - self._abierto_desde) >= self._ventana_s:
                self._estado = "semi_abierto"
                self._sonda_en_curso = False
            return self._estado

    def permitir(self) -> bool:
        with self._lock:
            if self._estado == "cerrado":
                return True
            if self._estado == "abierto":
                if (self._reloj() - self._abierto_desde) < self._ventana_s:
                    self._rechazos += 1
                    return False
                self._estado = "semi_abierto"
                self._sonda_en_curso = True
                self._sonda_desde = self._reloj()
                return True
            # semi_abierto: permite una sola sonda por vez; libera si la sonda expiró sin reporte.
            if not self._sonda_en_curso or (self._reloj() - self._sonda_desde) >= self._sonda_timeout_s:
                self._sonda_en_curso = True
                self._sonda_desde = self._reloj()
                return True
            self._rechazos += 1
            return False

    def liberar_sonda(self) -> None:
        """Libera una sonda en curso si fue abortada antes de invocar al servicio remoto."""
        with self._lock:
            self._sonda_en_curso = False

    def registrar_exito(self) -> None:
        with self._lock:
            self._fallos_consecutivos = 0
            self._estado = "cerrado"
            self._sonda_en_curso = False

    def registrar_fallo(self) -> None:
        with self._lock:
            self._fallos_consecutivos += 1
            self._sonda_en_curso = False
            if self._estado == "semi_abierto" or self._fallos_consecutivos >= self._umbral:
                if self._estado != "abierto":
                    self._aperturas += 1
                self._estado = "abierto"
                self._abierto_desde = self._reloj()

    def estadisticas(self) -> dict[str, int | str]:
        est = self.estado()
        with self._lock:
            return {
                "estado": est,
                "fallos_consecutivos": self._fallos_consecutivos,
                "aperturas": self._aperturas,
                "rechazos": self._rechazos,
            }
