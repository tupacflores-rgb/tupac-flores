"""Pruebas de observabilidad: logs JSON, trazas por correlation ID, métricas y versionado (Módulos 5.3 y 5.4)."""

from __future__ import annotations

import json
import logging

import pytest

from sistema.config import Config
from sistema.control.auditoria import ejecutar_cli
from sistema.control.observabilidad import (
    FormateadorJSON,
    RegistroMetricas,
    Trazador,
    contexto_traza,
    correlation_id_actual,
)
from sistema.versionado import PROMPTS, resumen_versiones


def test_formateador_json_propaga_correlation_id():
    formateador = FormateadorJSON()
    record = logging.LogRecord("sistema.test", logging.INFO, __file__, 10, "nota procesada %s", ("ok",), None)

    assert correlation_id_actual() is None
    with contexto_traza("NOTA-OBS-1"):
        assert correlation_id_actual() == "NOTA-OBS-1"
        linea = formateador.format(record)
    assert correlation_id_actual() is None

    datos = json.loads(linea)
    assert datos["nivel"] == "INFO"
    assert datos["logger"] == "sistema.test"
    assert datos["mensaje"] == "nota procesada ok"
    assert datos["correlation_id"] == "NOTA-OBS-1"
    assert "ts" in datos


def test_trazador_registra_spans_por_correlation_id_y_errores():
    trazador = Trazador()
    with trazador.span("OT-100", "analizar_escalado", equipo="B-101") as attrs:
        attrs["modelo"] = "gemini-3.5-flash-lite"

    with pytest.raises(RuntimeError):
        with trazador.span("OT-100", "llamar_nube"):
            raise RuntimeError("fallo_red")

    trazas = trazador.trazas_de("OT-100")
    assert len(trazas) == 2
    assert trazas[0]["span"] == "analizar_escalado"
    assert trazas[0]["ok"] is True
    assert trazas[0]["atributos"]["modelo"] == "gemini-3.5-flash-lite"
    assert trazas[1]["span"] == "llamar_nube"
    assert trazas[1]["ok"] is False
    assert trazas[1]["atributos"]["error"] == "RuntimeError"


def test_metricas_snapshot_y_exportacion_prometheus():
    m = RegistroMetricas()
    m.incrementar("notas_recibidas", 3)
    m.fijar("pendientes_sincronizar", 2)
    for lat in (10.0, 20.0, 30.0, 40.0, 100.0):
        m.observar_ms("alerta_seguridad", lat)

    snap = m.snapshot()
    assert snap["contadores"]["notas_recibidas"] == 3
    assert snap["gauges"]["pendientes_sincronizar"] == 2.0
    assert snap["latencias"]["alerta_seguridad"]["p50_ms"] == 30.0
    assert snap["latencias"]["alerta_seguridad"]["p95_ms"] == 100.0

    prom = m.exportar_prometheus()
    assert "sistema_notas_recibidas 3" in prom
    assert 'sistema_alerta_seguridad_ms{quantile="0.5"} 30.0' in prom


def test_versionado_de_prompts_y_modelos_y_cli():
    assert {"extraccion_parte", "vision_foto", "analisis_escalado"} <= set(PROMPTS)
    res = resumen_versiones()
    assert len(res["prompts"]) == 3
    assert "nube_primario" in res["modelos"]

    cli_json = json.loads(ejecutar_cli(["--versiones", "--json"], base=object()))
    assert cli_json["prompts"]["analisis_escalado"]["version"] == PROMPTS["analisis_escalado"].version
    assert Config.desde_entorno({"LOG_FORMATO": "texto"}).log_formato == "texto"
