"""Pruebas unitarias que verifican las remediaciones de la auditoría técnica."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
import threading
import time
import types
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from planta_contrato import Topicos
from planta_falsa import DEFINICION

from sistema.app import Agente
from sistema.config import Config
from sistema.conocimiento.corpus import Fragmento
from sistema.conocimiento.hibrido import ClienteEmb, RecuperadorHibrido
from sistema.control.auditoria import RegistroDecisiones
from sistema.control.observabilidad import RegistroMetricas, ServidorObservabilidad, Trazador
from sistema.control.presupuesto import Consumo, RegistroConsumo
from sistema.dominio.catalogo import Catalogo
from sistema.fotos import Fotos
from sistema.integraciones.gemini import ClienteGemini, RespuestaGemini
from sistema.integraciones.mqtt import ClienteMqtt, Entrante
from sistema.pipeline import Pipeline, _ConjuntoAcotado
from sistema.router import RouterModelos, _detectar_mime_imagen
from sistema.voz.dialogo import Dialogo, Estado, EstadoParte
from sistema.workflow.decisiones import DecisionPlanificador, firmar_decision, verificar_firma_decision

RAIZ = Path(__file__).resolve().parents[2]


def _cargar_modulo_con_stubs(nombre: str, ruta: Path, stubs: dict[str, types.ModuleType]):
    previos = {k: sys.modules.get(k) for k in stubs}
    sys.modules.update(stubs)
    try:
        spec = importlib.util.spec_from_file_location(nombre, ruta)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        for k, prev in previos.items():
            if prev is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = prev


# ---------------------------------------------------------------------------
# C-01: RecuperadorHibrido + ClienteEmb conectados en producción y con filtro equipo
# ---------------------------------------------------------------------------


def test_c01_recuperador_hibrido_consulta_emb_aun_con_equipo(tmp_path):
    llamadas_emb: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        cuerpo = json.loads(request.read())
        llamadas_emb.append(cuerpo.get("equipo"))
        return httpx.Response(200, json={"resultados": [{"cita": "MBP-4 §6.1", "coseno": 0.91}]})

    frag = Fragmento(
        cita="MBP-4 §6.1",
        documento="MBP-4",
        seccion="6.1",
        titulo="Empaquetadura B-101",
        texto="Goteo excesivo en empaquetadura de bomba B-101.",
        vigente=True,
        aplica=True,
        fabricante="Operadora",
        equipos=("B-101",),
    )

    # Usamos un recuperador real sobre un fragmento mínimo para verificar filtro + dense merge.
    from sistema.conocimiento.recuperador import Recuperador

    lexico = Recuperador([frag])
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        cli = ClienteEmb("http://emb.local", http=http)
        hib = RecuperadorHibrido(lexico, cli)
        res = hib.buscar("goteo empaquetadura bomba", k=3, equipo="B-101")

    assert llamadas_emb == ["B-101"]
    assert res and res[0].cita == "MBP-4 §6.1"

    cfg = Config.desde_entorno(
        {"DATABASE_URL": "postgresql://u:p@localhost/db", "EMB_URL": "http://emb:8000"}
    )
    cfg = Config(**{**cfg.__dict__, "journal_dir": str(tmp_path / "j"), "fotos_dir": str(tmp_path / "f")})
    agente = Agente(cfg)
    rec, cli_emb = agente._construir_recuperador()
    assert isinstance(rec, RecuperadorHibrido)
    assert isinstance(cli_emb, ClienteEmb)
    cli_emb.close()


# ---------------------------------------------------------------------------
# C-02: Procesador real de cola_sincronizacion (vision_nube, analisis_nube, nota/parte)
# ---------------------------------------------------------------------------


def test_c02_procesador_pendiente_sync_reintenta_y_confirma(tmp_path, monkeypatch):
    cfg = Config.desde_entorno(
        {
            "DATABASE_URL": "postgresql://u:p@localhost/db",
            "GOOGLE_API_KEY": "clave-sync",  # pragma: allowlist secret
        }
    )
    cfg = Config(**{**cfg.__dict__, "journal_dir": str(tmp_path / "j"), "fotos_dir": str(tmp_path / "f")})
    agente = Agente(cfg)
    agente.estado.enlace_ok = True

    foto_bytes = b"\x89PNG\r\n\x1a\n" + b"0" * 64
    monkeypatch.setattr(agente, "_obtener_imagen", lambda _url: foto_bytes)

    router_fake = MagicMock()
    router_fake.tiene_nube = True
    router_fake.analizar_imagen.return_value = MagicMock(estado="completa", error=None)
    router_fake.ultimo_origen = "nube_primario"
    agente._router = router_fake

    ok_vis = agente._procesar_pendiente_sync(
        {"tipo": "vision_nube", "clave": "VIS-1", "payload": {"url": "/media/fotos/f1.png"}}
    )
    assert ok_vis is True
    router_fake.analizar_imagen.assert_called_once()

    # Si está en circuito abierto, devuelve False para mantener el pendiente en cola FIFO.
    router_fake.analizar_imagen.return_value = MagicMock(estado="pendiente", error="circuit_breaker_abierto")
    assert (
        agente._procesar_pendiente_sync(
            {"tipo": "vision_nube", "clave": "VIS-2", "payload": {"url": "/media/fotos/f2.png"}}
        )
        is False
    )

    # analisis_nube sin evidencia retorna True sin romper; con evidencia invoca router.analizar_escalado.
    rec_fake = MagicMock()
    rec_fake.buscar.return_value = [
        MagicMock(
            cita="MBP-4 §6.1",
            fragmento=MagicMock(titulo="Empaquetadura", texto="Texto de prueba"),
            puntaje=0.9,
        )
    ]
    agente._recuperador = rec_fake
    ok_an = agente._procesar_pendiente_sync(
        {
            "tipo": "analisis_nube",
            "clave": "OT-EV-1",
            "payload": {"equipo": "B-101", "evento": {"id": "EV-1", "equipo": "B-101", "resumen": "goteo"}},
        }
    )
    assert ok_an is True
    router_fake.analizar_escalado.assert_called_once()


# ---------------------------------------------------------------------------
# C-03 #4: ServidorObservabilidad HTTP (/salud, /listo, /metrics, /trazas/<id>)
# ---------------------------------------------------------------------------


def test_c03_servidor_observabilidad_expone_salud_metricas_y_trazas():
    metricas = RegistroMetricas()
    metricas.incrementar("notas_recibidas", 3)
    metricas.observar_ms("pipeline_completa", 12.5)
    trazador = Trazador()
    with trazador.span("CORR-1", "paso_test", equipo="B-101"):
        pass

    listo_flag = {"ok": False}
    srv = ServidorObservabilidad(
        metricas,
        trazador,
        salud_fn=lambda: {"ok": True, "listo": listo_flag["ok"]},
        listo_fn=lambda: listo_flag["ok"],
        host="127.0.0.1",
        puerto=0,
    )
    parar = threading.Event()
    hilo = threading.Thread(target=srv.correr, args=(parar,), daemon=True)
    hilo.start()
    base = f"http://127.0.0.1:{srv.puerto}"
    try:
        with urllib.request.urlopen(f"{base}/salud", timeout=2) as r:
            assert r.status == 200 and json.loads(r.read())["ok"] is True

        with pytest.raises(urllib.error.HTTPError) as exc503:
            urllib.request.urlopen(f"{base}/listo", timeout=2)
        assert exc503.value.code == 503

        listo_flag["ok"] = True
        with urllib.request.urlopen(f"{base}/listo", timeout=2) as r:
            assert r.status == 200 and json.loads(r.read())["listo"] is True

        with urllib.request.urlopen(f"{base}/metrics", timeout=2) as r:
            texto = r.read().decode("utf-8")
            assert "sistema_notas_recibidas 3" in texto

        with urllib.request.urlopen(f"{base}/trazas/CORR-1", timeout=2) as r:
            trazas = json.loads(r.read())
            assert trazas["correlation_id"] == "CORR-1" and len(trazas["trazas"]) == 1
    finally:
        parar.set()
        hilo.join(timeout=2)


# ---------------------------------------------------------------------------
# C-05 & M-05: asr/servidor.py y emb/servidor.py no bloqueantes, acotados y con error_carga 500
# ---------------------------------------------------------------------------


def test_c05_m05_asr_servidor_concurrente_limites_y_error_carga(monkeypatch):
    np = pytest.importorskip("numpy")
    testclient_mod = pytest.importorskip("fastapi.testclient")
    TestClient = testclient_mod.TestClient
    fw_mod = types.ModuleType("faster_whisper")
    fw_audio = types.ModuleType("faster_whisper.audio")

    class _WhisperStub:
        def __init__(self, *_a, **_kw):
            pass

        def transcribe(self, *_a, **_kw):
            return [types.SimpleNamespace(text="bomba uno")], None

    fw_mod.WhisperModel = _WhisperStub  # type: ignore[attr-defined]
    fw_audio.decode_audio = lambda *_a, **_kw: np.zeros(1600, dtype=np.float32)  # type: ignore[attr-defined]

    asr_mod = _cargar_modulo_con_stubs(
        "asr_servidor_test",
        RAIZ / "asr" / "servidor.py",
        {"faster_whisper": fw_mod, "faster_whisper.audio": fw_audio},
    )

    monkeypatch.setattr(asr_mod, "_cargar", lambda: None)
    asr_mod._modelo = _WhisperStub()
    asr_mod._error_carga = None
    asr_mod._listo.set()

    # Evitar DoS por tamaño y parámetros fuera de rango
    monkeypatch.setattr(asr_mod, "MAX_AUDIO_BYTES", 32)
    with TestClient(asr_mod.app) as client:
        assert client.get("/salud").status_code == 200
        assert client.post("/transcribir", content=b"x" * 64).status_code == 413
        assert client.post("/transcribir?beam=500", content=b"wav").status_code == 422

        # No bloquea el event loop: /salud responde durante una transcripción lenta.
        entro = threading.Event()
        liberar = threading.Event()

        def _lenta(*_a, **_kw):
            entro.set()
            liberar.wait(timeout=3)
            return "listo"

        monkeypatch.setattr(asr_mod, "_transcribir", _lenta)
        salud_status: list[int] = []

        def _post_transcribir():
            r = client.post("/transcribir", content=b"wav")
            salud_status.append(r.status_code)

        t = threading.Thread(target=_post_transcribir, daemon=True)
        t.start()
        assert entro.wait(timeout=2)
        assert client.get("/salud").status_code == 200
        liberar.set()
        t.join(timeout=3)
        assert salud_status == [200]

        # M-05: falla de carga expone HTTP 500
        asr_mod._error_carga = "RuntimeError: peso faltante"
        assert client.get("/salud").status_code == 500


def test_c05_m05_emb_servidor_error_carga_y_filtro_equipo(monkeypatch):
    np = pytest.importorskip("numpy")
    testclient_mod = pytest.importorskip("fastapi.testclient")
    TestClient = testclient_mod.TestClient
    nucleo_mod = types.ModuleType("nucleo")
    corpus_mod = types.ModuleType("corpus")

    class _EmbedderStub:
        def embed(self, textos, *_a, **_kw):
            return np.ones((len(textos), 384), dtype=np.float32)

    nucleo_mod.Embedder = _EmbedderStub  # type: ignore[attr-defined]
    corpus_mod.cargar = lambda _ruta: []  # type: ignore[attr-defined]

    emb_mod = _cargar_modulo_con_stubs(
        "emb_servidor_test",
        RAIZ / "emb" / "servidor.py",
        {"nucleo": nucleo_mod, "corpus": corpus_mod},
    )
    monkeypatch.setattr(emb_mod, "_arrancar", lambda: None)

    sql_capturada: list[tuple[str, tuple]] = []

    class _ConnFake:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def execute(self, sql, params):
            sql_capturada.append((sql, params))
            return types.SimpleNamespace(fetchall=lambda: [("MBP-4 §6.1", 0.95, True, True)])

    monkeypatch.setattr(emb_mod.psycopg, "connect", lambda *_a, **_kw: _ConnFake())

    with TestClient(emb_mod.app) as client:
        emb_mod._error_carga = "RuntimeError: modelo corrupto"
        assert client.get("/salud").status_code == 500

        emb_mod._error_carga = None
        emb_mod._emb = _EmbedderStub()
        emb_mod._listo.set()
        r = client.post("/buscar", json={"pregunta": "goteo empaquetadura", "k": 3, "equipo": "B-101"})
        assert r.status_code == 200
        assert r.json()["resultados"][0]["cita"] == "MBP-4 §6.1"
        assert "cardinality(equipos) = 0 OR %s = ANY(equipos)" in sql_capturada[0][0]
        assert "B-101" in sql_capturada[0][1]


# ---------------------------------------------------------------------------
# C-06: matriz_capacidades sin prompt leakage de título y sin sesgo de supervivencia
# ---------------------------------------------------------------------------


def test_c06_matriz_capacidades_sin_leakage_y_denominador_honesto(monkeypatch):
    if str(RAIZ) not in sys.path:
        monkeypatch.syspath_prepend(str(RAIZ))
    import evaluacion.matriz_capacidades as mc

    dataset = json.loads((RAIZ / "evaluacion" / "datasets" / "tareas_tp3.json").read_text(encoding="utf-8"))
    prompts_vision: list[str] = []

    def _resp(modelo: str, datos: dict) -> RespuestaGemini:
        return RespuestaGemini(
            texto=json.dumps(datos),
            datos_json=datos,
            modelo=modelo,
            tokens_in=50,
            tokens_out=20,
            tokens_cached=0,
            costo_usd=0.0,
            ms=10,
        )

    class _GeminiBenchFake:
        def generar_json(self, modelo, prompt, _schema, *, imagen=None, **_kwargs):
            if imagen is not None:
                prompts_vision.append(prompt)
                if len(prompts_vision) == 1:
                    from sistema.integraciones.gemini import ErrorGemini

                    raise ErrorGemini("error_permanente_simulado")
                return _resp(modelo, {"severidad": "grave", "objeto": "tuberia", "descripcion": "dano"})
            if "opciones_validas" in prompt:
                return _resp(modelo, {"intencion": "confirmar"})
            if "evidencia_rag" in prompt:
                return _resp(modelo, {"tareas_sugeridas": ["T-B-EMP"], "citas": ["MBP-4 §6.1"]})
            return _resp(modelo, {"filas": []})

    res = mc.evaluar(dataset, Catalogo(DEFINICION), _GeminiBenchFake(), api_key="", voces_dir=None)
    assert len(prompts_vision) == len(dataset["vision"])
    for c in dataset["vision"]:
        for p in prompts_vision:
            assert c["titulo"] not in p

    fila_vision_nube = next(
        f for f in res["filas"] if f["tarea"] == "vision" and f["entorno"] == "nube (google)"
    )
    assert fila_vision_nube["casos"] == len(dataset["vision"])
    assert "errores_api=1" in fila_vision_nube["nota"]


# ---------------------------------------------------------------------------
# A-01, M-01, M-02: Estructuras acotadas, purga en disco, cache lectura imagen, MIME, backoff
# ---------------------------------------------------------------------------


def test_a01_estructuras_en_memoria_acotadas_y_purga_disco(tmp_path):
    rc = RegistroConsumo(max_filas=10)
    for i in range(15):
        rc(Consumo(f"N-{i}", "completa", pasos=1, tokens_in=10, tokens_out=5, ms=2))
    assert len(rc.filas) == 10
    tot = rc.totales()
    assert tot["notas"] == 15 and tot["tokens_in"] == 150

    rd = RegistroDecisiones(max_filas=10)
    for i in range(25):
        rd.registrar(f"CORR-{i}", "analisis", "local_codigo", "determinista")
    assert len(rd.filas) == 10

    cfg = Config.desde_entorno({})
    base_fake = MagicMock()
    reloj_fake = MagicMock()
    reloj_fake.ahora.return_value = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    dlg = Dialogo(cfg, MagicMock(), base_fake, lambda: Catalogo(DEFINICION), reloj_fake)
    dlg._max_estados = 5
    dlg._max_mensajes = 5
    for i in range(12):
        st = Estado(nota_id=f"N-{i}", ts="2026-01-01T00:00:00Z", estado=EstadoParte.confirmado)
        dlg._enviar(st, "hola", espera=False)
    assert len(dlg._estados) <= 5 and len(dlg._mensaje_nota) <= 5

    conjunto = _ConjuntoAcotado(maxlen=10)
    for i in range(25):
        conjunto.add(f"N-{i}")
    assert len(conjunto) == 10
    pl = Pipeline(
        MagicMock(),
        MagicMock(),
        lambda *_a: None,
        MagicMock(),
        lambda: Catalogo(DEFINICION),
    )
    assert isinstance(pl._alertadas, _ConjuntoAcotado)

    # Purga en disco (M-01 / A-01) + leer_bytes evita doble descarga (M-02)
    descargas = {"n": 0}

    def _descargar(url: str) -> bytes:
        descargas["n"] += 1
        return b"\x89PNG\r\n\x1a\n" + url.encode("utf-8")

    fotos = Fotos(_descargar, tmp_path / "fotos", max_fotos=50)
    fotos.encolar("N-1", ["/f1.png"])
    f1 = fotos.intentar("/f1.png")
    assert f1.descargada and f1.ruta is not None
    assert fotos.leer_bytes("/f1.png") is not None
    assert descargas["n"] == 1

    viejo = Path(f1.ruta)
    hace_10_dias = time.time() - 10 * 86400
    os.utime(viejo, (hace_10_dias, hace_10_dias))
    assert fotos.purgar_disco(dias=7) >= 1 and not viejo.exists()


def test_m02_mime_dinamico_y_backoff_en_router():
    assert _detectar_mime_imagen(b"\x89PNG\r\n\x1a\n...", "/a.jpg") == "image/png"
    assert _detectar_mime_imagen(b"RIFF\x00\x00\x00\x00WEBP", "/a") == "image/webp"
    assert _detectar_mime_imagen(b"GIF89a...", "/a") == "image/gif"
    assert _detectar_mime_imagen(b"\xff\xd8\xff\xe0...", "/a.bin") == "image/jpeg"

    llamadas = {"n": 0}
    esperas: list[float] = []

    def handler(_req: httpx.Request) -> httpx.Response:
        llamadas["n"] += 1
        if llamadas["n"] < 2:
            return httpx.Response(503, text="saturado")
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "steps": [
                    {
                        "type": "model_output",
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(
                                    {"severidad": "leve", "objeto": "bomba", "descripcion": "goteo"}
                                ),
                            }
                        ],
                    }
                ],
                "usage": {"total_input_tokens": 20, "total_output_tokens": 10, "total_cached_tokens": 0},
            },
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        router = RouterModelos(
            Config.desde_entorno({}),
            lambda: True,
            ClienteGemini("clave", http=http),
            max_reintentos_nube=2,
            backoff_base_s=0.5,
            backoff_max_s=2.0,
            esperar_fn=esperas.append,
        )
        res = router.analizar_imagen(b"\x89PNG\r\n\x1a\n" + b"0" * 16, url="/foto.png", correlation_id="C-1")

    assert res.estado == "completa" and llamadas["n"] == 2
    assert len(esperas) == 1 and esperas[0] >= 0.5


# ---------------------------------------------------------------------------
# A-02, M-04, A-06 #1: Colas separadas MQTT, poison-pill ack, reloj sin HTTP, HITL HMAC
# ---------------------------------------------------------------------------


def test_a02_mqtt_separa_sensores_acotados_y_autentica(monkeypatch):
    pw_calls: list[tuple[str, str | None]] = []

    class _MqttClientStub:
        def __init__(self, *_a, **_kw):
            pass

        def username_pw_set(self, user, password):
            pw_calls.append((user, password))

    monkeypatch.setattr("sistema.integraciones.mqtt.mqtt.Client", _MqttClientStub)
    cfg = Config.desde_entorno(
        {
            "DATABASE_URL": "postgresql://u:p@localhost/db",
            "MQTT_USUARIO": "agente-pia3",
            "MQTT_PASSWORD": "secreto-mqtt",  # pragma: allowlist secret
        }
    )
    cli = ClienteMqtt(cfg, max_entrantes=10, max_sensores=10)
    assert pw_calls == [("agente-pia3", "secreto-mqtt")]

    for i in range(12):
        msg = types.SimpleNamespace(topic="planta/sensores/B-101/p", payload=f"{i}".encode(), mid=i, qos=0)
        cli._al_recibir(None, None, msg)
    assert cli.sensores.qsize() == 10
    assert cli.entrantes.qsize() == 0

    nota_msg = types.SimpleNamespace(topic=Topicos.RECORRIDAS, payload=b"{}", mid=99, qos=1)
    cli._al_recibir(None, None, nota_msg)
    assert cli.entrantes.qsize() == 1


def test_m04_worker_entrada_acusa_poison_pill_tras_reintentos(tmp_path):
    cfg = Config.desde_entorno(
        {
            "DATABASE_URL": "postgresql://u:p@localhost/db",
            "MAX_REINTENTOS_MQTT": "2",
        }
    )
    cfg = Config(**{**cfg.__dict__, "journal_dir": str(tmp_path / "j"), "fotos_dir": str(tmp_path / "f")})
    agente = Agente(cfg)

    acusados: list[int] = []
    agente.mqtt = MagicMock()
    agente.mqtt.entrantes = __import__("queue").Queue()
    agente.mqtt.acusar = lambda e: acusados.append(e.mid)

    def _boom(_e: Entrante) -> None:
        raise RuntimeError("fallo permanente de parseo")

    agente._procesar_entrante = _boom  # type: ignore[method-assign]
    agente._reencolar_diferido = lambda e, _d, _p: agente.mqtt.entrantes.put(e)  # type: ignore[method-assign]

    parar = threading.Event()
    hilo = threading.Thread(target=agente._worker_entrada, args=(parar,), daemon=True)
    hilo.start()
    agente.mqtt.entrantes.put(Entrante("planta/recorrida", b"{}", mid=42, qos=1))

    t0 = time.monotonic()
    while time.monotonic() - t0 < 3.0 and not acusados:
        time.sleep(0.05)
    parar.set()
    hilo.join(timeout=2)

    assert acusados == [42]
    assert agente.journal.extraer({"mqtt_error"})


def test_a03_es_vieja_usa_reloj_cacheado_sin_http(tmp_path):
    cfg = Config.desde_entorno({"DATABASE_URL": "postgresql://u:p@localhost/db", "NOTA_VIEJA_HORAS": "12"})
    cfg = Config(**{**cfg.__dict__, "journal_dir": str(tmp_path / "j"), "fotos_dir": str(tmp_path / "f")})
    agente = Agente(cfg)

    llamadas_http = {"n": 0}
    agente.api.estado = lambda: llamadas_http.__setitem__("n", llamadas_http["n"] + 1) or {"ts": ""}  # type: ignore[assignment]
    t_planta = datetime(2026, 4, 1, 10, 0, tzinfo=UTC)
    agente.reloj.fijar(t_planta)

    assert agente.es_vieja(t_planta - timedelta(hours=24)) is True
    assert agente.es_vieja(t_planta - timedelta(minutes=10)) is False
    assert llamadas_http["n"] == 0


def test_a06_hitl_hmac_acepta_firma_valida_y_rechaza_invalida(tmp_path):
    secreto = "clave-hmac-plant"  # pragma: allowlist secret
    firma_ok = firmar_decision("OT-1", "aprobada", "planificador_a", secreto)
    dec_ok = DecisionPlanificador(
        orden_id="OT-1", decision="aprobada", aprobador="planificador_a", firma=firma_ok
    )
    assert verificar_firma_decision(dec_ok, secreto) is True
    assert (
        verificar_firma_decision(DecisionPlanificador(orden_id="OT-1", decision="aprobada"), secreto) is False
    )

    cfg = Config.desde_entorno({"DATABASE_URL": "postgresql://u:p@localhost/db", "HITL_HMAC_SECRET": secreto})
    cfg = Config(**{**cfg.__dict__, "journal_dir": str(tmp_path / "j"), "fotos_dir": str(tmp_path / "f")})
    agente = Agente(cfg)
    reanudadas: list[tuple[str, dict, str]] = []
    agente._reanudar_workflow = lambda oid, resp, nodo: reanudadas.append((oid, resp, nodo))  # type: ignore[method-assign]

    # Sin firma -> rechazada y auditada
    agente._recibir_decision(
        {"orden_id": "OT-1", "decision": "aprobada"}, DecisionPlanificador, "esperar_decision"
    )
    assert reanudadas == []
    assert any(f.tarea == "hitl_rechazada" for f in agente.decisiones.filas)

    # Con firma válida -> reanudada con aprobador
    agente._recibir_decision(
        {"orden_id": "OT-1", "decision": "aprobada", "aprobador": "planificador_a", "firma": firma_ok},
        DecisionPlanificador,
        "esperar_decision",
    )
    assert reanudadas == [
        ("OT-1", {"decision": "aprobada", "aprobador": "planificador_a"}, "esperar_decision")
    ]
    assert any(
        f.tarea == "hitl" and f.resultado.get("aprobador") == "planificador_a"
        for f in agente.decisiones.filas
    )


def test_sha256_usado_en_dedup_presupuesto_no_sha1():
    contenido = (RAIZ / "src" / "sistema" / "control" / "presupuesto.py").read_text(encoding="utf-8")
    assert "hashlib.sha1" not in contenido
    assert "hashlib.sha256" in contenido
    assert hashlib.sha256(b"x").hexdigest()  # sanity
