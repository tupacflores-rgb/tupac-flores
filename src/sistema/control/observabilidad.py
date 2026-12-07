"""Observabilidad: logs estructurados JSON, trazas por correlation ID y métricas operativas (Módulo 5.3)."""

from __future__ import annotations

import json
import logging
import statistics
import threading
import time
from collections import deque
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import cast
from urllib.parse import unquote

CORRELATION_ID: ContextVar[str | None] = ContextVar("correlation_id", default=None)


def correlation_id_actual() -> str | None:
    return CORRELATION_ID.get()


@contextmanager
def contexto_traza(correlation_id: str | None) -> Generator[None, None, None]:
    """Propaga `correlation_id` por ContextVar dentro del hilo actual."""
    token = CORRELATION_ID.set(correlation_id)
    try:
        yield
    finally:
        CORRELATION_ID.reset(token)


class FormateadorJSON(logging.Formatter):
    """Formateador de logs en una sola línea JSON por registro con `correlation_id`."""

    def format(self, record: logging.LogRecord) -> str:
        evento: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds"),
            "nivel": record.levelname,
            "logger": record.name,
            "mensaje": record.getMessage(),
        }
        cid = getattr(record, "correlation_id", None) or CORRELATION_ID.get()
        if cid:
            evento["correlation_id"] = cid
        if record.exc_info:
            evento["excepcion"] = self.formatException(record.exc_info)
        return json.dumps(evento, ensure_ascii=False)


def configurar_logging(formato: str = "json", nivel: str = "INFO") -> None:
    """Configura el root logger en formato JSON estructurado o texto plano."""
    raiz = logging.getLogger()
    raiz.setLevel(getattr(logging, nivel.upper(), logging.INFO))
    if not raiz.handlers:
        raiz.addHandler(logging.StreamHandler())
    formateador: logging.Formatter
    if formato.strip().lower() == "texto":
        formateador = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    else:
        formateador = FormateadorJSON()
    for handler in raiz.handlers:
        handler.setFormatter(formateador)


@dataclass(frozen=True)
class SpanTraza:
    correlation_id: str
    span: str
    inicio_ts: str
    ms: float
    ok: bool
    atributos: dict[str, object] = field(default_factory=dict)

    def a_dict(self) -> dict[str, object]:
        return asdict(self)


class Trazador:
    """Almacena trazas por `correlation_id` con ventana acotada en memoria."""

    def __init__(self, max_trazas: int = 1000):
        self._spans: deque[SpanTraza] = deque(maxlen=max(10, max_trazas))
        self._lock = threading.Lock()

    @contextmanager
    def span(
        self, correlation_id: str, nombre: str, **atributos: object
    ) -> Generator[dict[str, object], None, None]:
        datos = dict(atributos)
        inicio_iso = datetime.now(UTC).isoformat(timespec="milliseconds")
        t0 = time.monotonic()
        ok = True
        try:
            yield datos
        except Exception as exc:
            ok = False
            datos.setdefault("error", type(exc).__name__)
            raise
        finally:
            ms = round((time.monotonic() - t0) * 1000.0, 2)
            traza = SpanTraza(
                correlation_id=correlation_id,
                span=nombre,
                inicio_ts=inicio_iso,
                ms=ms,
                ok=ok,
                atributos=datos,
            )
            with self._lock:
                self._spans.append(traza)

    def trazas_de(self, correlation_id: str) -> list[dict[str, object]]:
        with self._lock:
            return [s.a_dict() for s in self._spans if s.correlation_id == correlation_id]


class RegistroMetricas:
    """Contadores, gauges y latencias p50/p95 en memoria thread-safe con exportación Prometheus."""

    def __init__(self, max_muestras_latencia: int = 500):
        self._lock = threading.Lock()
        self._contadores: dict[str, int] = {}
        self._gauges: dict[str, float] = {}
        self._latencias: dict[str, deque[float]] = {}
        self._latencia_count: dict[str, int] = {}
        self._latencia_sum_ms: dict[str, float] = {}
        self._max_muestras = max(10, max_muestras_latencia)

    def incrementar(self, nombre: str, valor: int = 1) -> int:
        with self._lock:
            nuevo = self._contadores.get(nombre, 0) + int(valor)
            self._contadores[nombre] = nuevo
            return nuevo

    def fijar(self, nombre: str, valor: float) -> None:
        with self._lock:
            self._gauges[nombre] = float(valor)

    def observar_ms(self, nombre: str, ms: float) -> None:
        valor = max(0.0, float(ms))
        with self._lock:
            cola = self._latencias.setdefault(nombre, deque(maxlen=self._max_muestras))
            cola.append(valor)
            self._latencia_count[nombre] = self._latencia_count.get(nombre, 0) + 1
            self._latencia_sum_ms[nombre] = self._latencia_sum_ms.get(nombre, 0.0) + valor

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            lat_resumen: dict[str, dict[str, float | int]] = {}
            for nombre, valores in self._latencias.items():
                xs = sorted(valores)
                if not xs:
                    continue
                idx95 = min(len(xs) - 1, max(0, round(0.95 * len(xs)) - 1))
                lat_resumen[nombre] = {
                    "count": self._latencia_count.get(nombre, len(xs)),
                    "sum_ms": round(self._latencia_sum_ms.get(nombre, sum(xs)), 2),
                    "p50_ms": round(statistics.median(xs), 2),
                    "p95_ms": round(xs[idx95], 2),
                    "max_ms": round(xs[-1], 2),
                }
            return {
                "contadores": dict(self._contadores),
                "gauges": dict(self._gauges),
                "latencias": lat_resumen,
            }

    def exportar_prometheus(self) -> str:
        snap = self.snapshot()
        contadores = cast(dict[str, float], snap["contadores"])
        gauges = cast(dict[str, float], snap["gauges"])
        latencias = cast(dict[str, dict[str, float]], snap["latencias"])
        lineas: list[str] = []
        for k, v in sorted(contadores.items()):
            lineas.append(f"# TYPE sistema_{k} counter")
            lineas.append(f"sistema_{k} {v}")
        for k, v in sorted(gauges.items()):
            lineas.append(f"# TYPE sistema_{k} gauge")
            lineas.append(f"sistema_{k} {v}")
        for k, stats in sorted(latencias.items()):
            lineas.append(f"# TYPE sistema_{k}_ms summary")
            lineas.append(f'sistema_{k}_ms{{quantile="0.5"}} {stats["p50_ms"]}')
            lineas.append(f'sistema_{k}_ms{{quantile="0.95"}} {stats["p95_ms"]}')
            lineas.append(f"sistema_{k}_ms_sum {stats['sum_ms']}")
            lineas.append(f"sistema_{k}_ms_count {int(stats['count'])}")
        return "\n".join(lineas) + ("\n" if lineas else "")


class _HTTPServerDaemon(ThreadingHTTPServer):
    daemon_threads = True


class ServidorObservabilidad:
    """Servidor HTTP interno (`ThreadingHTTPServer`) para `/salud`, `/listo`, `/metrics` y `/trazas/<id>`."""

    def __init__(
        self,
        metricas: RegistroMetricas,
        trazador: Trazador,
        *,
        salud_fn: Callable[[], dict[str, object]],
        listo_fn: Callable[[], bool],
        host: str = "127.0.0.1",
        puerto: int = 8080,
    ):
        self._metricas = metricas
        self._trazador = trazador
        self._salud_fn = salud_fn
        self._listo_fn = listo_fn
        self._httpd = _HTTPServerDaemon((host, puerto), self._crear_handler())

    @property
    def puerto(self) -> int:
        return int(self._httpd.server_address[1])

    def _crear_handler(self) -> type[BaseHTTPRequestHandler]:
        srv = self

        class Handler(BaseHTTPRequestHandler):
            timeout = 5.0

            def log_message(self, format: str, *args: object) -> None:
                return

            def _responder(self, status: int, content_type: str, cuerpo: str) -> None:
                data = cuerpo.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                ruta = self.path.split("?", 1)[0]
                if ruta == "/salud":
                    datos = srv._salud_fn()
                    status = 200 if datos.get("ok", True) else 503
                    self._responder(status, "application/json; charset=utf-8", json.dumps(datos))
                elif ruta == "/listo":
                    ok = bool(srv._listo_fn())
                    self._responder(
                        200 if ok else 503,
                        "application/json; charset=utf-8",
                        json.dumps({"listo": ok}),
                    )
                elif ruta == "/metrics":
                    srv._salud_fn()  # refresca gauges vivos antes de exportar
                    texto = srv._metricas.exportar_prometheus()
                    self._responder(200, "text/plain; version=0.0.4; charset=utf-8", texto)
                elif ruta.startswith("/trazas/"):
                    cid = unquote(ruta.removeprefix("/trazas/"))
                    trazas = srv._trazador.trazas_de(cid)
                    self._responder(
                        200,
                        "application/json; charset=utf-8",
                        json.dumps({"correlation_id": cid, "trazas": trazas}, ensure_ascii=False),
                    )
                else:
                    self._responder(404, "application/json; charset=utf-8", '{"error": "no_encontrado"}')

        return Handler

    def correr(self, parar: threading.Event) -> None:
        self._httpd.timeout = 0.5
        try:
            while not parar.is_set():
                self._httpd.handle_request()
        finally:
            self._httpd.server_close()

    def cerrar(self) -> None:
        self._httpd.server_close()
