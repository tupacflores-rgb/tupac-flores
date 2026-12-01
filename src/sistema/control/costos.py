"""Cálculo de costos, presupuesto para 1.000 notas, caching y reducción de contexto (Módulo 4.4)."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True)
class TarifaModelo:
    modelo: str
    input_por_millon_usd: float
    output_por_millon_usd: float
    cached_input_por_millon_usd: float = 0.0
    proveedor: str = "local"


# Tarifas de referencia por millón de tokens (USD). Los modelos locales corren dentro de la cuota de planta
# con costo marginal de API = USD 0.
TARIFAS: dict[str, TarifaModelo] = {
    "determinista": TarifaModelo("determinista", 0.0, 0.0, 0.0, "local"),
    "faster-whisper-small": TarifaModelo("faster-whisper-small", 0.0, 0.0, 0.0, "local"),
    "multilingual-e5-small": TarifaModelo("multilingual-e5-small", 0.0, 0.0, 0.0, "local"),
    "qwen3.5:2b-q4_K_M": TarifaModelo("qwen3.5:2b-q4_K_M", 0.0, 0.0, 0.0, "local"),
    "qwen3.5:2b": TarifaModelo("qwen3.5:2b", 0.0, 0.0, 0.0, "local"),
    "qwen3.5:0.8b": TarifaModelo("qwen3.5:0.8b", 0.0, 0.0, 0.0, "local"),
    "qwen2.5:1.5b": TarifaModelo("qwen2.5:1.5b", 0.0, 0.0, 0.0, "local"),
    "gemini-3.5-flash-lite": TarifaModelo("gemini-3.5-flash-lite", 0.30, 2.50, 0.03, "google"),
    "gemini-3.5-flash": TarifaModelo("gemini-3.5-flash", 0.75, 4.50, 0.075, "google"),
    "gemini-3.1-flash-lite": TarifaModelo("gemini-3.1-flash-lite", 0.25, 1.50, 0.025, "google"),
    "gemini-4-hydrogen": TarifaModelo("gemini-4-hydrogen", 1.50, 7.50, 0.075, "google"),
}


def tarifa_de(modelo: str) -> TarifaModelo:
    return TARIFAS.get(modelo, TarifaModelo(modelo, 0.0, 0.0, 0.0, "desconocido"))


def calcular_costo_usd(
    modelo: str,
    tokens_in: int,
    tokens_out: int,
    tokens_cached: int = 0,
) -> float:
    """Calcula el costo estimado en USD separando tokens de entrada cacheados y no cacheados."""
    tarifa = tarifa_de(modelo)
    entrada_total = max(0, int(tokens_in))
    cacheados = max(0, min(int(tokens_cached), entrada_total))
    no_cacheados = entrada_total - cacheados
    salida = max(0, int(tokens_out))
    total = (
        no_cacheados * tarifa.input_por_millon_usd
        + cacheados * tarifa.cached_input_por_millon_usd
        + salida * tarifa.output_por_millon_usd
    ) / 1_000_000.0
    return round(total, 8)


def presupuesto_mil_notas(
    costo_promedio_nota_usd: float,
    costo_promedio_orden_usd: float,
    ordenes_por_mil_notas: float = 120.0,
) -> dict[str, float]:
    """Proyecta el presupuesto operativo para 1.000 notas y su tasa esperada de órdenes."""
    nota_usd = max(0.0, float(costo_promedio_nota_usd))
    orden_usd = max(0.0, float(costo_promedio_orden_usd))
    ordenes_esperadas = max(0.0, float(ordenes_por_mil_notas))
    notas_usd = round(nota_usd * 1000.0, 6)
    ordenes_usd = round(orden_usd * ordenes_esperadas, 6)
    return {
        "costo_por_nota_usd": round(nota_usd, 8),
        "costo_por_orden_usd": round(orden_usd, 8),
        "ordenes_por_mil_notas": ordenes_esperadas,
        "notas_usd": notas_usd,
        "ordenes_usd": ordenes_usd,
        "total_1000_notas_usd": round(notas_usd + ordenes_usd, 6),
    }


def compactar_evidencia_rag(
    evidencia: list[dict[str, object]],
    max_fragmentos: int = 3,
    max_chars: int = 450,
) -> tuple[list[dict[str, object]], dict[str, float | int]]:
    """Reduce contexto antes de consultar modelos de nube deduplicando citas y acotando fragmentos."""
    chars_antes = sum(len(str(item.get("texto") or "")) for item in evidencia if isinstance(item, dict))
    compacta: list[dict[str, object]] = []
    vistas: set[str] = set()
    for item in evidencia:
        if not isinstance(item, dict):
            continue
        cita = str(item.get("cita") or "").strip()
        if cita and cita in vistas:
            continue
        if cita:
            vistas.add(cita)
        texto = " ".join(str(item.get("texto") or "").split())
        if len(texto) > max_chars:
            texto = texto[: max_chars - 3].rstrip() + "..."
        compacta.append(
            {
                "cita": cita,
                "titulo": str(item.get("titulo") or ""),
                "texto": texto,
                "puntaje": item.get("puntaje", 0.0),
            }
        )
        if len(compacta) >= max_fragmentos:
            break
    chars_despues = sum(len(str(item["texto"])) for item in compacta)
    reduccion = ((chars_antes - chars_despues) / chars_antes * 100.0) if chars_antes > 0 else 0.0
    return compacta, {
        "fragmentos_antes": len(evidencia),
        "fragmentos_despues": len(compacta),
        "chars_antes": chars_antes,
        "chars_despues": chars_despues,
        "reduccion_pct": round(reduccion, 2),
    }


def compactar_historial(
    historial: list[dict[str, object]],
    max_ordenes: int = 4,
) -> list[dict[str, object]]:
    """Conserva solo los campos esenciales de las órdenes históricas más recientes."""
    salida: list[dict[str, object]] = []
    for item in historial[:max_ordenes]:
        if not isinstance(item, dict):
            continue
        salida.append(
            {
                "id": item.get("id") or item.get("orden_id"),
                "equipo": item.get("equipo"),
                "tareas": item.get("tareas", []),
                "aviso": str(item.get("aviso") or "")[:160],
                "trabajo_realizado": str(item.get("trabajo_realizado") or "")[:160],
            }
        )
    return salida


def clave_canonica(*partes: object) -> str:
    serializado = json.dumps(partes, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(serializado.encode("utf-8")).hexdigest()


class CacheResultados:
    """Caché LRU acotada con TTL en memoria para evitar llamadas repetidas a modelos de nube."""

    def __init__(
        self,
        max_items: int = 256,
        ttl_s: float = 3600.0,
        reloj: Callable[[], float] = time.monotonic,
    ):
        self._max_items = max(1, max_items)
        self._ttl_s = max(0.0, ttl_s)
        self._reloj = reloj
        self._datos: OrderedDict[str, tuple[object, float]] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def obtener(self, clave: str) -> object | None:
        ahora = self._reloj()
        with self._lock:
            entrada = self._datos.get(clave)
            if entrada is None:
                self.misses += 1
                return None
            valor, expira = entrada
            if expira > 0 and ahora > expira:
                self._datos.pop(clave, None)
                self.misses += 1
                return None
            self._datos.move_to_end(clave)
            self.hits += 1
            return valor

    def guardar(self, clave: str, valor: object) -> None:
        expira = self._reloj() + self._ttl_s if self._ttl_s > 0 else 0.0
        with self._lock:
            self._datos[clave] = (valor, expira)
            self._datos.move_to_end(clave)
            while len(self._datos) > self._max_items:
                self._datos.popitem(last=False)

    def estadisticas(self) -> dict[str, float | int]:
        with self._lock:
            total = self.hits + self.misses
            tasa = (self.hits / total) if total > 0 else 0.0
            return {
                "entradas": len(self._datos),
                "hits": self.hits,
                "misses": self.misses,
                "hit_rate": round(tasa, 4),
            }
