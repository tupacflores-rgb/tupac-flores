"""Pruebas de confiabilidad: backoff, circuit breaker, idempotencia y concurrencia multinota (Módulo 5.2)."""

from __future__ import annotations

import threading
from datetime import UTC, datetime

import httpx
from planta_contrato import NotaRecorrida, RespuestaOperador, TipoEvento, Topicos
from planta_falsa import DEFINICION

from sistema.config import Config
from sistema.control.auditoria import RegistroDecisiones
from sistema.deteccion.eventos import construir as construir_eventos
from sistema.dominio.catalogo import Catalogo
from sistema.estado import EstadoCompartido, RelojPlanta
from sistema.integraciones.enlace import MonitorEnlace
from sistema.integraciones.gemini import ClienteGemini
from sistema.integraciones.resiliencia import CircuitBreaker, calcular_backoff_s
from sistema.persistencia.journal import Journal
from sistema.persistencia.salida import Salida
from sistema.pipeline import Pipeline
from sistema.router import RouterModelos
from sistema.sincronizacion import Sincronizacion
from sistema.voz.dialogo import Dialogo


def test_backoff_exponencial_y_circuit_breaker():
    assert calcular_backoff_s(1, base_s=1.0, maximo_s=10.0) == 1.0
    assert calcular_backoff_s(2, base_s=1.0, maximo_s=10.0) == 2.0
    assert calcular_backoff_s(4, base_s=1.0, maximo_s=10.0) == 8.0
    assert calcular_backoff_s(6, base_s=1.0, maximo_s=10.0) == 10.0

    ahora = [0.0]
    cb = CircuitBreaker(umbral_fallos=3, ventana_enfriamiento_s=30.0, reloj=lambda: ahora[0])
    assert cb.estado() == "cerrado" and cb.permitir() is True

    cb.registrar_fallo()
    cb.registrar_fallo()
    assert cb.estado() == "cerrado"
    cb.registrar_fallo()
    assert cb.estado() == "abierto"
    assert cb.permitir() is False  # corta rápido sin esperar red

    ahora[0] = 31.0
    assert cb.estado() == "semi_abierto"
    assert cb.permitir() is True
    assert cb.permitir() is False  # una sola sonda concurrente

    cb.registrar_fallo()
    assert cb.estado() == "abierto"

    ahora[0] = 62.0
    assert cb.permitir() is True
    cb.registrar_exito()
    assert cb.estado() == "cerrado"


def test_monitor_enlace_aplica_backoff_y_resetea_al_recuperar():
    respuestas = iter([False, False, False, True])
    monitor = MonitorEnlace(
        "enlace:3128",
        "generativelanguage.googleapis.com:443",
        intervalo_ok_s=3.0,
        backoff_base_s=2.0,
        backoff_max_s=6.0,
        sondeo=lambda _p, _d: next(respuestas),
    )
    ok1, esp1 = monitor.verificar()
    ok2, esp2 = monitor.verificar()
    ok3, esp3 = monitor.verificar()
    assert (ok1, esp1) == (False, 2.0)
    assert (ok2, esp2) == (False, 4.0)
    assert (ok3, esp3) == (False, 6.0)
    assert monitor.breaker.estado() == "abierto"

    ok4, esp4 = monitor.verificar()
    assert (ok4, esp4) == (True, 3.0)
    assert monitor.breaker.estado() == "cerrado"


def test_router_circuit_breaker_corta_llamadas_nube_y_recupera():
    llamadas = 0

    def responder(req: httpx.Request) -> httpx.Response:
        nonlocal llamadas
        llamadas += 1
        return httpx.Response(503, json={"error": "caido"}, request=req)

    ahora = [0.0]
    cb = CircuitBreaker(umbral_fallos=2, ventana_enfriamiento_s=20.0, reloj=lambda: ahora[0])
    reg = RegistroDecisiones()
    cfg = Config.desde_entorno({})

    with httpx.Client(transport=httpx.MockTransport(responder)) as http:
        router = RouterModelos(
            cfg,
            lambda: True,
            ClienteGemini("clave-prueba", http=http),
            registro=reg,
            circuit_breaker=cb,
        )
        # 2 fallas abren el circuito
        h1 = router.analizar_imagen(b"img-1", url="/1.jpg", correlation_id="OT-1")
        h2 = router.analizar_imagen(b"img-2", url="/2.jpg", correlation_id="OT-2")
        assert h1.estado == "pendiente" and h2.estado == "pendiente"
        assert cb.estado() == "abierto"
        antes = llamadas

        # 3ra llamada con circuito abierto NO toca HTTP
        h3 = router.analizar_imagen(b"img-3", url="/3.jpg", correlation_id="OT-3")
        assert h3.error == "circuit_breaker_abierto"
        assert llamadas == antes


def test_idempotencia_eventos_y_varias_notas_concurrentes_sin_romperse(tmp_path):
    cat = Catalogo(DEFINICION)
    ts = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)

    # 1. Ids derivados deterministas en reintentos/reinicios
    from sistema.dominio.parte import Fila

    e1 = construir_eventos("NOTA-REP-1", ts, [Fila("B-101", "presion_descarga_local", 115.0, "kg/cm2")], cat)
    e2 = construir_eventos("NOTA-REP-1", ts, [Fila("B-101", "presion_descarga_local", 115.0, "kg/cm2")], cat)
    assert [e.id for e in e1] == [e.id for e in e2]

    # 2. 12 notas concurrentes atravesando Pipeline + Dialogo + Sincronizacion + Auditoria
    class BaseMem:
        def __init__(self):
            self.lock = threading.Lock()
            self.dialogos = {}
            self.mensajes = {}
            self.transcripciones = {}
            self.salidas = {}

        def guardar_transcripcion(self, nota_id, texto):
            with self.lock:
                self.transcripciones[nota_id] = texto

        def encolar_salida(self, id_, topico, payload, timeout_ms=None):
            with self.lock:
                if id_ in self.salidas:
                    return False
                self.salidas[id_] = {"topico": topico, "payload": payload, "estado": "a_publicar"}
                return True

        def estado_salida(self, id_, timeout_ms=None):
            with self.lock:
                f = self.salidas.get(id_)
                return f["estado"] if f else None

        def marcar_publicada(self, id_, timeout_ms=None):
            with self.lock:
                if id_ in self.salidas:
                    self.salidas[id_]["estado"] = "publicada"

        def salidas_pendientes(self, limite=50):
            return []

        def guardar_dialogo(self, nota_id, estado):
            with self.lock:
                self.dialogos[nota_id] = estado

        def cargar_dialogo(self, nota_id):
            with self.lock:
                return self.dialogos.get(nota_id)

        def registrar_mensaje(self, mensaje_id, nota_id):
            with self.lock:
                self.mensajes[mensaje_id] = nota_id

        def nota_de_mensaje(self, mensaje_id):
            with self.lock:
                return self.mensajes.get(mensaje_id)

    base = BaseMem()
    publicados: list[tuple[str, object]] = []
    pub_lock = threading.Lock()

    def publicar(topico, modelo) -> bool:
        with pub_lock:
            publicados.append((topico, modelo))
        return True

    salida = Salida(base, Journal(str(tmp_path / "journal")), publicar)
    estado = EstadoCompartido()
    sync = Sincronizacion(estado)
    reg = RegistroDecisiones()
    cfg = Config(confirmacion_estricta=False, journal_dir=str(tmp_path / "journal"))
    dialogo = Dialogo(cfg, salida, base, lambda: cat, RelojPlanta())
    confirmadas: list[str] = []
    dialogo.al_confirmar = lambda est: confirmadas.append(est.nota_id)

    class AsrFake:
        def listo(self) -> bool:
            return True

        def transcribir(self, audio: bytes, carril: str = "completa"):
            texto = audio.decode("utf-8")
            return type("R", (), {"texto": texto, "duracion_s": 2.0, "tiempo_s": 0.01})()

    class ApiFake:
        def descargar(self, url: str) -> bytes:
            return url.encode("utf-8")

        def historian(self, *_args):
            return []

    pipe = Pipeline(
        ApiFake(),
        AsrFake(),
        base.guardar_transcripcion,
        salida,
        lambda: cat,
        registro_decisiones=reg,
    )
    pipe.posterior = lambda n, t, d: (sync.registrar(n.id), dialogo.procesar_nota(n, t, d))

    notas = [
        NotaRecorrida(
            id=f"NOTA-CONC-{i:02d}",
            ts=ts,
            operador="Op",
            audio_url=(
                f"Hay olor a gas cerca de la bomba {i}"
                if i % 4 == 0
                else "La uno está en ciento doce kilos de descarga."
            ),
            fotos=[],
            recorrida_id="R-1",
        )
        for i in range(12)
    ]

    errores: list[Exception] = []

    def trabajador(nota: NotaRecorrida) -> None:
        try:
            pipe.atender_seguridad(nota, audio=nota.audio_url.encode("utf-8"))
            pipe.atender(nota, audio=nota.audio_url.encode("utf-8"))
        except Exception as exc:
            errores.append(exc)

    hilos = [threading.Thread(target=trabajador, args=(n,)) for n in notas]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join(timeout=10)

    assert errores == []
    assert len(base.transcripciones) == 12
    alertas = [m for t, m in publicados if t == Topicos.EVENTOS and m.tipo == TipoEvento.alerta_seguridad]
    assert len({a.id for a in alertas}) == 3  # i=0, 4, 8
    # Confirmación concurrente en diálogo
    tablet_con_preg = [
        m for t, m in publicados if t == Topicos.TABLET and getattr(m, "espera_respuesta", False)
    ]
    assert len(tablet_con_preg) >= 9
    for msg in tablet_con_preg:
        dialogo.procesar_respuesta(
            RespuestaOperador(
                id=f"R-{msg.id}",
                ts=ts,
                mensaje_id=msg.id,
                operador="Op",
                texto="Sí, confirmo.",
                audio_url=None,
            )
        )
    assert len(confirmadas) >= 9
    assert len(reg.filas) >= 12
