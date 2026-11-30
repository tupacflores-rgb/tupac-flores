"""Pruebas unitarias para ClienteGemini, RouterModelos, escalamiento, caché y degradación controlada."""

from __future__ import annotations

import json

import httpx
import pytest

from sistema.config import Config
from sistema.control.auditoria import RegistroDecisiones
from sistema.estado import EstadoCompartido
from sistema.integraciones.gemini import ClienteGemini, ErrorGemini
from sistema.router import POLITICA_TAREAS, RouterModelos
from sistema.sincronizacion import Sincronizacion


def _respuesta_gemini(payload_json: dict, tokens_in: int = 300, tokens_out: int = 80, cached: int = 50):
    return {
        "status": "completed",
        "steps": [{"type": "model_output", "content": [{"type": "text", "text": json.dumps(payload_json)}]}],
        "usage": {
            "total_input_tokens": tokens_in,
            "total_output_tokens": tokens_out,
            "total_cached_tokens": cached,
        },
    }


def test_cliente_gemini_envia_header_y_parsea_texto_e_imagen():
    llamadas: list[dict] = []

    def responder(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-goog-api-key"] == "clave-prueba"
        cuerpo = json.loads(request.read())
        llamadas.append(cuerpo)
        return httpx.Response(
            200, json=_respuesta_gemini({"severidad": "grave", "objeto": "bomba", "descripcion": "rotura"})
        )

    with httpx.Client(transport=httpx.MockTransport(responder)) as http:
        cliente = ClienteGemini("clave-prueba", http=http)
        r1 = cliente.generar_json(
            "gemini-3.5-flash-lite",
            "Analizar falla",
            {"type": "object"},
            system_instruction="Sistema",
        )
        r2 = cliente.generar_json(
            "gemini-3.5-flash-lite",
            "Analizar foto",
            {"type": "object"},
            imagen=b"img-bytes",
        )

    assert r1.datos_json["severidad"] == "grave"
    assert r2.datos_json["objeto"] == "bomba"
    assert r1.tokens_in == 300 and r1.tokens_out == 80 and r1.tokens_cached == 50
    assert r1.costo_usd > 0
    assert isinstance(llamadas[0]["input"], str)
    assert isinstance(llamadas[1]["input"], list)
    assert llamadas[1]["input"][0]["type"] == "user_input"


def test_cliente_gemini_rechaza_clave_vacia_y_propaga_errores():
    with pytest.raises(ValueError, match="GOOGLE_API_KEY"):
        ClienteGemini("")

    with httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(503, json={"error": "sobrecargado"}, request=req)
        )
    ) as http:
        cliente = ClienteGemini("clave-prueba", http=http)
        with pytest.raises(ErrorGemini, match="http_503"):
            cliente.generar_json("gemini-3.5-flash-lite", "hola", {"type": "object"})


def test_router_vision_nube_cache_y_fallback_sin_enlace():
    llamadas = 0

    def responder(request: httpx.Request) -> httpx.Response:
        nonlocal llamadas
        llamadas += 1
        return httpx.Response(
            200,
            json=_respuesta_gemini(
                {"severidad": "grave", "objeto": "brida", "descripcion": "rotura en descarga"}
            ),
        )

    estado = EstadoCompartido()
    sync = Sincronizacion(estado)
    reg = RegistroDecisiones()
    cfg = Config.desde_entorno({"GOOGLE_API_KEY": "clave-prueba"})

    with httpx.Client(transport=httpx.MockTransport(responder)) as http:
        cliente = ClienteGemini("clave-prueba", http=http)
        router = RouterModelos(cfg, lambda: estado.enlace_ok, cliente, registro=reg, sincronizacion=sync)

        # 1. Con enlace: va a la nube
        h1 = router.analizar_imagen(b"foto-1", url="/fotos/1.jpg", correlation_id="OT-1")
        assert h1.estado == "completa"
        assert h1.severidad == "grave"
        assert llamadas == 1

        # 2. Misma imagen: acierta caché sin volver a llamar a Gemini
        h2 = router.analizar_imagen(b"foto-1", url="/fotos/1.jpg", correlation_id="OT-1")
        assert h2.estado == "completa"
        assert llamadas == 1

        # 3. Sin enlace + imagen nueva: fallback local pendiente y encola en sincronización
        estado.enlace_ok = False
        h3 = router.analizar_imagen(b"foto-2", url="/fotos/2.jpg", correlation_id="OT-2")
        assert h3.estado == "pendiente"
        assert h3.error == "sin_enlace"
        assert estado.pendientes == 1

    decisiones = reg.consultar()
    assert [d["destino"] for d in reversed(decisiones)] == ["nube", "cache_local", "fallback_local"]


def test_router_analisis_escala_por_baja_confianza_y_rechaza_citas_inventadas():
    modelos_usados: list[str] = []

    def responder(request: httpx.Request) -> httpx.Response:
        cuerpo = json.loads(request.read())
        modelos_usados.append(cuerpo["model"])
        if cuerpo["model"] == "gemini-3.5-flash-lite":
            return httpx.Response(
                200,
                json=_respuesta_gemini(
                    {
                        "confianza": "baja",
                        "causas": [],
                        "tareas_sugeridas": ["T-B-VAL"],
                        "citas": ["MBP-4 §6"],
                    }
                ),
            )
        return httpx.Response(
            200,
            json=_respuesta_gemini(
                {
                    "confianza": "alta",
                    "causas": [
                        {"descripcion": "Válvula dañada", "cita": "MBP-4 §6", "evidencia": "golpeteo"}
                    ],
                    "tareas_sugeridas": ["T-B-VAL"],
                    "citas": ["MBP-4 §6"],
                }
            ),
        )

    estado = EstadoCompartido()
    reg = RegistroDecisiones()
    cfg = Config.desde_entorno({})
    evidencia = [{"cita": "MBP-4 §6", "titulo": "Válvulas", "texto": "golpeteo F02", "puntaje": 0.9}]

    with httpx.Client(transport=httpx.MockTransport(responder)) as http:
        cliente = ClienteGemini("clave-prueba", http=http)
        router = RouterModelos(cfg, lambda: estado.enlace_ok, cliente, registro=reg)
        prop, ev = router.analizar_escalado(
            {"id": "EV-1", "resumen": "golpeteo fuerte"},
            evidencia,
            texto_contexto="golpeteo fuerte",
            equipo="B-102",
            historial=[],
            fallback_fn=lambda: (
                {"causas": [], "tareas_sugeridas": ["I-VIB"], "citas": ["MBP-4 §6"]},
                evidencia,
            ),
            codigos_validos={"T-B-VAL", "I-VIB"},
            correlation_id="OT-EV-1",
        )

    assert modelos_usados == ["gemini-3.5-flash-lite", "gemini-3.5-flash"]
    assert prop["tareas_sugeridas"] == ["T-B-VAL"]
    assert len(reg.consultar(correlation_id="OT-EV-1")) == 2

    # Si la nube inventa una cita inexistente, cae al fallback local seguro
    def responder_alucinacion(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_respuesta_gemini(
                {
                    "confianza": "alta",
                    "causas": [],
                    "tareas_sugeridas": ["T-B-VAL"],
                    "citas": ["CITA-INVENTADA"],
                }
            ),
        )

    with httpx.Client(transport=httpx.MockTransport(responder_alucinacion)) as http:
        router_2 = RouterModelos(cfg, lambda: True, ClienteGemini("clave-prueba", http=http), registro=reg)
        prop_fb, _ = router_2.analizar_escalado(
            {"id": "EV-2", "resumen": "vibracion"},
            evidencia,
            texto_contexto="vibracion",
            equipo="B-102",
            historial=[],
            fallback_fn=lambda: (
                {"causas": [], "tareas_sugeridas": ["I-VIB"], "citas": ["MBP-4 §6"]},
                evidencia,
            ),
            codigos_validos={"T-B-VAL", "I-VIB"},
            correlation_id="OT-EV-2",
        )
    assert prop_fb["tareas_sugeridas"] == ["I-VIB"]


def test_politica_cubre_las_siete_tareas():
    assert set(POLITICA_TAREAS) == {
        "transcripcion",
        "extraccion",
        "respuesta",
        "alerta",
        "analisis",
        "vision",
        "cierre",
    }
