"""Pruebas de cálculo de costos, caching, compactación y auditoría de decisiones."""

from __future__ import annotations

import json

import pytest

from sistema.control.auditoria import RegistroDecisiones, ejecutar_cli
from sistema.control.costos import (
    CacheResultados,
    calcular_costo_usd,
    clave_canonica,
    compactar_evidencia_rag,
    compactar_historial,
    presupuesto_mil_notas,
)


def test_calcular_costo_usd_con_y_sin_cache():
    assert calcular_costo_usd("qwen3.5:2b-q4_K_M", 1000, 200) == 0.0
    assert calcular_costo_usd("determinista", 500, 50) == 0.0

    # gemini-3.5-flash-lite: $0.30/M in, $2.50/M out, $0.03/M cached
    sin_cache = calcular_costo_usd("gemini-3.5-flash-lite", tokens_in=1000, tokens_out=200, tokens_cached=0)
    assert sin_cache == pytest.approx(0.0008, rel=1e-6)

    con_cache = calcular_costo_usd("gemini-3.5-flash-lite", tokens_in=1000, tokens_out=200, tokens_cached=800)
    # 200*0.30 + 800*0.03 + 200*2.50 = 60 + 24 + 500 = 584 / 1e6 = 0.000584
    assert con_cache == pytest.approx(0.000584, rel=1e-6)
    assert con_cache < sin_cache


def test_presupuesto_mil_notas():
    pres = presupuesto_mil_notas(
        costo_promedio_nota_usd=0.0, costo_promedio_orden_usd=0.0006, ordenes_por_mil_notas=120
    )
    assert pres["notas_usd"] == 0.0
    assert pres["ordenes_usd"] == pytest.approx(0.072, rel=1e-6)
    assert pres["total_1000_notas_usd"] == pytest.approx(0.072, rel=1e-6)


def test_compactar_evidencia_y_historial_reducen_contexto():
    evidencia = [
        {"cita": "C1", "titulo": "T1", "texto": "A" * 800, "puntaje": 0.9},
        {"cita": "C1", "titulo": "T1 dup", "texto": "B" * 800, "puntaje": 0.8},
        {"cita": "C2", "titulo": "T2", "texto": "C" * 800, "puntaje": 0.7},
        {"cita": "C3", "titulo": "T3", "texto": "D" * 800, "puntaje": 0.6},
        {"cita": "C4", "titulo": "T4", "texto": "E" * 800, "puntaje": 0.5},
    ]
    compacta, stats = compactar_evidencia_rag(evidencia, max_fragmentos=3, max_chars=200)
    assert len(compacta) == 3
    assert [c["cita"] for c in compacta] == ["C1", "C2", "C3"]
    assert all(len(str(c["texto"])) <= 200 for c in compacta)
    assert stats["chars_despues"] < stats["chars_antes"]
    assert stats["reduccion_pct"] > 50.0

    historial = [
        {"id": f"OT-{i}", "equipo": "B-101", "tareas": ["T-B-VAL"], "aviso": "x" * 300} for i in range(8)
    ]
    hist_comp = compactar_historial(historial, max_ordenes=4)
    assert len(hist_comp) == 4
    assert len(hist_comp[0]["aviso"]) == 160


def test_cache_resultados_lru_ttl_y_estadisticas():
    tiempo = [0.0]
    cache = CacheResultados(max_items=2, ttl_s=10.0, reloj=lambda: tiempo[0])
    k1 = clave_canonica("vision", "sha1")
    k2 = clave_canonica("vision", "sha2")
    k3 = clave_canonica("vision", "sha3")

    assert cache.obtener(k1) is None
    cache.guardar(k1, {"sev": "alta"})
    assert cache.obtener(k1) == {"sev": "alta"}

    cache.guardar(k2, {"sev": "baja"})
    cache.guardar(k3, {"sev": "media"})  # desaloja a k1 por LRU
    assert cache.obtener(k1) is None
    assert cache.obtener(k2) == {"sev": "baja"}

    tiempo[0] = 20.0  # expira TTL
    assert cache.obtener(k2) is None
    assert cache.estadisticas()["hits"] == 2
    assert cache.estadisticas()["misses"] == 3


def test_registro_decisiones_y_cli():
    class BaseFake:
        def __init__(self):
            self.items = []

        def registrar_decision(self, d: dict) -> None:
            self.items.append(d)

        def consultar_decisiones(self, correlation_id=None, tarea=None, limite=100):
            return [
                d
                for d in reversed(self.items)
                if (correlation_id is None or d["correlation_id"] == correlation_id)
                and (tarea is None or d["tarea"] == tarea)
            ][:limite]

        def resumen_costos_decisiones(self):
            return {
                "llamadas": len(self.items),
                "tokens_in": sum(x["tokens_in"] for x in self.items),
                "tokens_out": sum(x["tokens_out"] for x in self.items),
                "tokens_cached": sum(x["tokens_cached"] for x in self.items),
                "costo_usd": sum(x["costo_usd"] for x in self.items),
                "cache_hits": sum(1 for x in self.items if x["cache_hit"]),
                "por_tarea_modelo": [],
            }

    base = BaseFake()
    reg = RegistroDecisiones(base)
    reg.registrar(
        "OT-EV-1",
        "analisis",
        "nube",
        "gemini-3.5-flash-lite",
        tools=[{"name": "rag_buscar", "args": {"equipo": "B-102", "k": 3}}],
        tokens_in=600,
        tokens_out=100,
        tokens_cached=200,
        ms=420,
        resultado={"tareas": ["T-B-VAL"]},
    )
    reg.registrar(
        "NOTA-00001",
        "transcripcion",
        "local_modelo",
        "faster-whisper-small",
        ms=310,
    )

    salida_json = json.loads(ejecutar_cli(["--orden", "OT-EV-1", "--json"], base=base))
    assert len(salida_json) == 1
    assert salida_json[0]["tools"][0]["name"] == "rag_buscar"

    resumen = json.loads(ejecutar_cli(["--resumen-costos", "--json"], base=base))
    assert resumen["llamadas"] == 2
    assert resumen["tokens_in"] == 600
    assert resumen["costo_usd"] > 0.0
