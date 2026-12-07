"""Cliente del servicio `asr` (transcripción local en su propio contenedor)."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

import httpx

log = logging.getLogger("sistema.asr")


@dataclass(frozen=True)
class Transcripcion:
    texto: str
    duracion_s: float
    tiempo_s: float


class ClienteAsr:
    def __init__(
        self,
        url: str,
        timeout_s: float = 90.0,
        http: httpx.Client | None = None,
        ttl_ok_s: float = 30.0,
    ):
        # Directo por planta-lan, nunca por el proxy del enlace.
        self._owns_http = http is None
        self._http = http or httpx.Client(base_url=url, timeout=timeout_s, trust_env=False)
        self._ttl_ok_s = max(1.0, float(ttl_ok_s))
        self._lock = threading.Lock()
        self._ok = False
        self._ultimo_chequeo = 0.0

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def listo(self) -> bool:
        """True cuando el modelo está cargado y calentado; revalida periódicamente tras `ttl_ok_s`."""
        with self._lock:
            ahora = time.monotonic()
            if self._ok and (ahora - self._ultimo_chequeo) < self._ttl_ok_s:
                return True
            if not self._ok and (ahora - self._ultimo_chequeo) < 1.0:
                return False
            self._ultimo_chequeo = ahora
        try:
            ok = self._http.get("/salud", timeout=2.0).status_code == 200
        except httpx.HTTPError:
            ok = False
        with self._lock:
            self._ok = ok
            return self._ok

    def transcribir(self, audio: bytes, carril: str = "completa") -> Transcripcion:
        """`carril="seguridad"`: pasada rápida (beam 1, sin marcas de tiempo, prompt de emergencia)."""
        r = self._http.post(
            "/transcribir",
            params={"carril": carril},
            content=audio,
            headers={"Content-Type": "application/octet-stream"},
        )
        r.raise_for_status()
        d = r.json()
        return Transcripcion(d["texto"], d["duracion_s"], d["tiempo_s"])
