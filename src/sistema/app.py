"""Arranque y orquestación del agente.

Workers (cada uno supervisado, ver supervisor.py):
  latido        publica `sistema/estado` cada 30 s; independiente de todo lo demás
  observabilidad expone `/salud`, `/listo`, `/metrics` (Prometheus) y `/trazas/<id>` en red interna
  base          aplica el esquema y reintenta hasta que PostgreSQL responda
  reloj         sigue el reloj simulado de la planta y carga la definición de equipos
  enlace        sondea el enlace con la nube
  entrada       consume mensajes QoS 1 por MQTT, guarda y recién entonces acusa
  sensores      consume telemetría QoS 0 (`planta/sensores/#`) sin bloquear notas críticas
  recupera      importa a la base lo que quedó en el journal local y purga retención
"""

from __future__ import annotations

import json
import logging
import queue
import signal
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import psycopg
from langchain_core.runnables import RunnableConfig
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command
from planta_contrato import EventoSistema, NotaCierre, NotaRecorrida, RespuestaOperador, TipoEvento, Topicos
from pydantic import ValidationError

from .config import Config
from .conocimiento.corpus import cargar as cargar_corpus
from .conocimiento.hibrido import ClienteEmb, RecuperadorHibrido
from .conocimiento.recuperador import Recuperador
from .control import (
    Presupuesto,
    RegistroConsumo,
    RegistroDecisiones,
    RegistroMetricas,
    Trazador,
    configurar_logging,
    contexto_traza,
)
from .control.observabilidad import ServidorObservabilidad
from .deteccion.eventos import construir as construir_eventos
from .deteccion.sensores import DetectorSostenido
from .dominio.catalogo import Catalogo
from .dominio.rango import RangoHistorico
from .dominio.tendencia import Tendencia
from .estado import EstadoCompartido, RelojPlanta
from .fotos import Fotos
from .herramientas.catalogo import cargar_materiales
from .integraciones.asr import ClienteAsr
from .integraciones.enlace import MonitorEnlace
from .integraciones.gemini import ClienteGemini
from .integraciones.mqtt import ClienteMqtt, Entrante
from .integraciones.planta_api import PlantaApi
from .integraciones.vision import ClienteVision
from .latido import Latido
from .persistencia.base import Base
from .persistencia.journal import Journal
from .persistencia.salida import Salida
from .pipeline import Pipeline, _ConjuntoAcotado
from .respaldo import RespaldoLLM
from .router import RouterModelos
from .sincronizacion import Sincronizacion
from .supervisor import Supervisor
from .voz.dialogo import Dialogo, Estado, ts_de
from .workflow.analisis import _tareas_basicas
from .workflow.decisiones import (
    Decision,
    DecisionInspector,
    DecisionPlanificador,
    DecisionSupervisor,
    verificar_firma_decision,
)
from .workflow.grafo import WorkflowState, _codigos_validos_equipo, grafo_con_postgres
from .workflow.modelos import RecuperadorProtocol
from .workflow.topicos import (
    TOPICO_DECISION_INSPECTOR,
    TOPICO_DECISION_PLANIFICADOR,
    TOPICO_DECISION_SUPERVISOR,
)

log = logging.getLogger("sistema.app")

# Used to defer an early MQTT message, while treating messages for later stages as stale.
_ORDEN_WORKFLOW = {
    nombre: posicion
    for posicion, nombre in enumerate(
        (
            "analizar_fotos",
            "analizar_escalado",
            "redactar_orden",
            "revisar_orden",
            "evaluar_aprobacion",
            "rechazar_orden",
            "guardar_pendiente",
            "esperar_decision",
            "guardar_aprobada",
            "esperar_cierre",
            "esperar_nuevo_cierre",
            "marcar_ejecutada",
            "interpretar_cierre",
            "comparar_cierre",
            "esperar_supervisor",
            "cerrar_orden",
            "esperar_inspector",
            "guardar_observada",
            "calcular_habilita",
            "emitir_habilita",
        )
    )
}


class WorkflowAunNoListo(RuntimeError):
    """El hilo aún no llegó a la interrupción MQTT correspondiente."""


class Agente:
    def __init__(self, config: Config):
        self.config = config
        self.sup = Supervisor()
        self._workflow: CompiledStateGraph[WorkflowState, None, WorkflowState, WorkflowState] | None = None
        self._workflow_listo = threading.Event()
        self._workflow_reinicio = threading.Event()
        self._workflow_lock = threading.RLock()
        self._workflow_jobs: queue.Queue[tuple[EventoSistema, tuple[str, ...]]] = queue.Queue()
        self._recuperador: RecuperadorProtocol | None = None
        self._router: RouterModelos | None = None
        self._intentos_mqtt: dict[tuple[str, int], int] = {}
        self._intentos_wf_no_listo: dict[tuple[str, int], int] = {}
        self._nonces_hitl = _ConjuntoAcotado(maxlen=5000)
        self._nonces_lock = threading.Lock()
        self._sensores_lock = threading.Lock()
        self._estados_lock = threading.Lock()
        self._timers_lock = threading.Lock()
        self._timers_reencolado: set[threading.Timer] = set()
        self._servidor_obs: ServidorObservabilidad | None = None

        self.estado = EstadoCompartido()
        self.reloj = RelojPlanta()
        self.mqtt = ClienteMqtt(config)
        self.api = PlantaApi(config.planta_url)
        self.base = Base(config.database_url)
        self.journal = Journal(config.journal_dir)
        self.salida = Salida(self.base, self.journal, lambda t, m: self.mqtt.publicar(t, m, qos=1))
        self.asr = ClienteAsr(config.asr_url)
        self.definicion: dict | None = None
        self._catalogo: Catalogo | None = None
        self._materiales = cargar_materiales()
        self.consumo = RegistroConsumo(self.base)
        self.decisiones = RegistroDecisiones(self.base)
        self.trazador = Trazador()
        self.metricas = RegistroMetricas()
        self.fotos = Fotos(
            lambda url: self.api.descargar(url, timeout_s=3.0, reintentos=2),
            config.fotos_dir,
            self.base,
            recuperar_notas=self.recuperar_journal_notas,
        )
        self._detector_sensores: DetectorSostenido | None = None
        self._estados_equipo: tuple[float, dict[str, str]] = (0.0, {})
        self.pipeline = Pipeline(
            self.api,
            self.asr,
            self.base.guardar_transcripcion,
            self.salida,
            lambda: self.catalogo,
            presupuesto=Presupuesto(
                config.presupuesto_pasos, config.presupuesto_tokens, config.timeout_nota_s
            ),
            registro=self.consumo,
            registro_decisiones=self.decisiones,
            trazador=self.trazador,
            metricas=self.metricas,
        )

        self.tendencia = Tendencia(self.api.historian, lambda: self.catalogo)
        self.rango = RangoHistorico(
            lambda tag, variable: [
                float(v)
                for m in self.api.historian(tag, variable)
                if isinstance((v := m.get("valor")), (int, float))
            ]
        )
        self.respaldo = (
            RespaldoLLM(
                config.llm_url,
                config.llm_modelo,
                config.llm_timeout_s,
                config.llm_max_tokens,
                registro=self.consumo,
                registro_decisiones=self.decisiones,
            )
            if config.llm_url
            else None
        )
        self.dialogo = Dialogo(
            config,
            self.salida,
            self.base,
            lambda: self.catalogo,
            self.reloj,
            rango=self.rango,
            respaldo=self.respaldo,
            recuperar_notas=self.recuperar_journal_notas,
        )
        self.pipeline.posterior = self._nota_procesada
        self.sync = Sincronizacion(
            self.estado,
            base=self.base,
            procesador=self._procesar_pendiente_sync,
        )
        self.dialogo.al_confirmar = self.al_confirmar_parte

        # Ganchos de entrada (se reemplazan en los tests).
        self.al_recibir_nota: Callable[[NotaRecorrida], None] = self.pipeline.encolar
        self.al_recibir_respuesta: Callable[[RespuestaOperador], None] = self.dialogo.encolar_respuesta
        self.componentes_listos: list[Callable[[], bool]] = [self.asr.listo]
        self.recuperadores: list[Callable[[], object]] = []

        self.latido = Latido(
            config,
            publicar=lambda m: self.mqtt.publicar(Topicos.ESTADO, m, qos=1),
            estado=self.estado,
            reloj=self.reloj,
            listo=self.listo,
        )

    @property
    def catalogo(self) -> Catalogo | None:
        if self._catalogo is None and self.definicion is not None:
            self._catalogo = Catalogo(self.definicion)
        return self._catalogo

    def _nota_procesada(self, nota: NotaRecorrida, texto: str, deteccion) -> None:
        """Una nota procesada con el enlace caído (alerta, borrador o parte) queda sin sincronizar."""
        self.sync.registrar(
            nota.id,
            tipo="nota",
            payload={
                "nota_id": nota.id,
                "texto_len": len(texto),
                "alerta": deteccion.codigo if deteccion is not None else None,
            },
        )
        self.dialogo.encolar_nota(nota, texto, deteccion)

    def al_confirmar_parte(self, est: Estado) -> None:
        """El operador confirmó el parte: recién ahora hay eventos (uno por equipo)."""
        cat = self.catalogo
        if cat is None:
            return
        eventos = construir_eventos(
            est.nota_id,
            ts_de(est),
            est.filas,
            cat,
            nombre_equipo=lambda t: cat.equipos[t].nombres[0],
            tendencia=self.tendencia.describir,
            foto=self.fotos.descripcion,
        )
        if eventos:
            self.salida.emitir_lote([(e.id, Topicos.EVENTOS, e) for e in eventos])
            for evento in eventos:
                fotos = tuple(
                    dict.fromkeys(fila.foto for fila in est.filas if fila.tag == evento.equipo and fila.foto)
                )
                self._encolar_workflow(evento, fotos)
        self.sync.registrar(
            est.nota_id,
            tipo="parte",
            payload={
                "nota_id": est.nota_id,
                "filas": len(est.filas),
                "eventos": [e.id for e in eventos],
            },
        )

    # -- estado de arranque y observabilidad --------------------------------------------------------

    def listo(self) -> bool:
        return (
            self.base.lista.is_set()
            and self.definicion is not None
            and self.mqtt.conectado.is_set()
            and all(c() for c in self.componentes_listos)
        )

    def salud_snapshot(self) -> dict[str, object]:
        self.metricas.fijar("enlace_ok", 1.0 if self.estado.enlace_ok else 0.0)
        self.metricas.fijar("pendientes_sincronizar", float(self.estado.pendientes))
        self.metricas.fijar("listo", 1.0 if self.listo() else 0.0)
        return {
            "ok": not self.sup.parar.is_set(),
            "listo": self.listo(),
            "enlace_ok": self.estado.enlace_ok,
            "pendientes_sincronizar": self.estado.pendientes,
            "base_lista": self.base.lista.is_set(),
            "mqtt_conectado": self.mqtt.conectado.is_set(),
        }

    # -- imágenes y sincronización diferida ---------------------------------------------------------

    def _obtener_imagen(self, url: str) -> bytes:
        local = self.fotos.leer_bytes(url)
        if local is not None:
            return local
        return self.api.descargar(url)

    def _sincronizar_vision_nube(self, payload: dict, clave: str) -> bool:
        nube_configurada = bool(self.config.google_api_key or self.config.nvidia_vision_url)
        if not nube_configurada:
            return True
        if self._router is None or not self._router.tiene_nube:
            return False
        url = str(payload.get("url") or "")
        if not url:
            return True
        try:
            imagen = self._obtener_imagen(url)
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            log.warning("sync visión %s error HTTP %d para %s", clave, status, url)
            # 4xx permanentes (ej. 404/410) no deben bloquear indefinidamente la cola FIFO.
            return 400 <= status < 500 and status != 429
        except (httpx.HTTPError, OSError, ValueError) as exc:
            log.warning("sync visión %s no pudo leer imagen %s: %s", clave, url, exc)
            return False
        cid = str(payload.get("correlation_id") or clave)
        hallazgo = self._router.analizar_imagen(imagen, url=url, correlation_id=cid)
        self.decisiones.registrar(
            cid,
            "sincronizacion",
            "nube" if hallazgo.estado == "completa" else "local_codigo",
            self.config.gemini_modelo_vision,
            resultado={
                "tipo": "vision_nube",
                "url": url,
                "hallazgo": hallazgo.model_dump(mode="json"),
            },
        )
        if hallazgo.estado == "completa":
            return True
        return hallazgo.error not in {"sin_enlace", "circuit_breaker_abierto"}

    def _historial_para_sync(self, payload: dict[str, Any], equipo: str) -> list[dict[str, object]]:
        raw = payload.get("historial")
        if isinstance(raw, list):
            return [item for item in raw if isinstance(item, dict)]
        if not equipo:
            return []
        try:
            bruto = self.api.historial_ordenes(equipo)
            return [item for item in bruto if isinstance(item, dict)] if isinstance(bruto, list) else []
        except (httpx.HTTPError, OSError, ValueError):
            return []

    def _sincronizar_analisis_nube(self, payload: dict, clave: str) -> bool:
        if not self.config.google_api_key:
            self.decisiones.registrar(
                clave,
                "sincronizacion",
                "local_codigo",
                "determinista",
                resultado={"tipo": "analisis_nube", "estado": "sin_api_key"},
            )
            return True
        if self._router is None:
            return False
        equipo = str(payload.get("equipo") or "")
        evento = payload.get("evento")
        if not isinstance(evento, dict):
            evento = {"id": payload.get("evento_id", clave), "equipo": equipo, "resumen": ""}
        texto_ctx = str(payload.get("texto_contexto") or evento.get("resumen") or "")
        evidencia: list[dict[str, object]] = []
        if self._recuperador is not None and texto_ctx:
            res = self._recuperador.buscar(texto_ctx, k=5, equipo=equipo or None)
            evidencia = [
                {
                    "cita": r.cita,
                    "titulo": r.fragmento.titulo,
                    "texto": r.fragmento.texto[:1200],
                    "puntaje": r.puntaje,
                }
                for r in res
            ]
        if not evidencia:
            return True
        cid = str(payload.get("correlation_id") or clave)
        codigos_validos = _codigos_validos_equipo(self._materiales, equipo) if equipo else None
        tareas_base = set(_tareas_basicas(texto_ctx, equipo)) if (equipo and texto_ctx) else None
        historial = self._historial_para_sync(payload, equipo)
        propuesta, _ = self._router.analizar_escalado(
            evento,
            evidencia,
            texto_contexto=texto_ctx,
            equipo=equipo,
            historial=historial,
            fallback_fn=lambda: ({"causas": [], "tareas_sugeridas": ["I-VIB"], "citas": []}, evidencia),
            codigos_validos=codigos_validos,
            materiales=self._materiales,
            tareas_base_sintoma=tareas_base,
            correlation_id=cid,
        )
        origen = self._router.ultimo_origen
        self.decisiones.registrar(
            cid,
            "sincronizacion",
            "nube" if origen == "nube" else "local_codigo",
            self.config.gemini_modelo_analisis,
            resultado={
                "tipo": "analisis_nube",
                "origen": origen,
                "tareas_sugeridas": propuesta.get("tareas_sugeridas", []),
                "citas": propuesta.get("citas", []),
            },
        )
        if origen == "fallback_local" and (
            not self.estado.enlace_ok or self._router.breaker.estado() == "abierto"
        ):
            return False
        return True

    def _procesar_pendiente_sync(self, item: dict) -> bool:
        tipo = str(item.get("tipo") or "nota")
        clave = str(item.get("clave") or "?")
        raw_payload = item.get("payload")
        payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
        if tipo == "vision_nube":
            ok = self._sincronizar_vision_nube(payload, clave)
        elif tipo == "analisis_nube":
            ok = self._sincronizar_analisis_nube(payload, clave)
        else:
            self.salida.recuperar()
            self.decisiones.registrar(
                clave,
                "sincronizacion",
                "nube" if self.estado.enlace_ok else "local_codigo",
                "cola_fifo",
                resultado={"tipo": tipo, "payload": payload},
            )
            ok = True
        if ok:
            self.metricas.incrementar("sync_items_procesados")
        return ok

    # -- workers ------------------------------------------------------------------------------------

    def _worker_base(self, parar: threading.Event) -> None:
        self.base.iniciar(parar)
        if self.base.lista.is_set():
            self.recuperar_journal_notas()
            self.sync.recuperar_pendientes()
        parar.wait()

    def _construir_recuperador(self) -> tuple[RecuperadorProtocol, ClienteEmb | None]:
        directorio_corpus = Path(__file__).resolve().parent / "datos" / "documentos"
        lexico = Recuperador(cargar_corpus(directorio_corpus))
        if not self.config.emb_url:
            return lexico, None
        cliente_emb = ClienteEmb(self.config.emb_url)
        return RecuperadorHibrido(lexico, cliente_emb), cliente_emb

    def _loop_workflow(self, parar: threading.Event) -> None:
        while not parar.is_set() or not self._workflow_jobs.empty():
            if self._workflow_reinicio.is_set():
                raise RuntimeError("Se recreará el checkpointer tras perder la conexión a PostgreSQL")
            try:
                evento, fotos = self._workflow_jobs.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._iniciar_workflow(evento, fotos)
            except psycopg.OperationalError:
                self._workflow_reinicio.set()
                self._workflow_jobs.put((evento, fotos))
                raise
            except Exception:
                log.exception("falló el workflow del evento %s", evento.id)
            finally:
                self._workflow_jobs.task_done()

    def _worker_workflow(self, parar: threading.Event) -> None:
        while not parar.is_set() and not self.base.lista.wait(0.5):
            pass
        if parar.is_set():
            return

        self._workflow_reinicio.clear()
        recuperador, cliente_emb = self._construir_recuperador()
        cliente_vision = (
            ClienteVision(self.config.nvidia_vision_url) if self.config.nvidia_vision_url else None
        )
        cliente_gemini = (
            ClienteGemini(self.config.google_api_key, timeout_s=self.config.gemini_timeout_s)
            if self.config.google_api_key
            else None
        )
        router = RouterModelos(
            self.config,
            enlace_ok=lambda: self.estado.enlace_ok,
            cliente_gemini=cliente_gemini,
            cliente_vision_alt=cliente_vision,
            registro=self.decisiones,
            sincronizacion=self.sync,
            metricas=self.metricas,
        )
        self._recuperador = recuperador
        self._router = router
        try:
            with grafo_con_postgres(
                self.config.database_url,
                salida=self.salida,
                cliente_asr=self.asr,
                descargar_audio=self.api.descargar,
                cliente_vision=cliente_vision,
                descargar_imagen=self._obtener_imagen,
                asignar_numero_habilita=self.base.asignar_numero_habilita,
                buscar_orden_abierta=self.base.orden_abierta_igual,
                registrar_estado_orden=self.base.registrar_estado_orden,
                recuperador=recuperador,
                obtener_historial_ordenes=self.api.historial_ordenes,
                router=router,
                registro_decisiones=self.decisiones,
                ahora_fn=self.reloj.ahora,
            ) as grafo:
                with self._workflow_lock:
                    self._workflow = grafo
                    self._workflow_listo.set()
                try:
                    self._loop_workflow(parar)
                finally:
                    with self._workflow_lock:
                        self._workflow = None
                        self._workflow_listo.clear()
        finally:
            self._recuperador = None
            self._router = None
            for cliente in (cliente_emb, cliente_vision, cliente_gemini):
                if cliente is not None:
                    cliente.close()

    def _worker_reloj(self, parar: threading.Event) -> None:
        while not parar.is_set():
            try:
                if self.definicion is None:
                    self.definicion = self.api.planta()
                    log.info("definición de la planta cargada (%d equipos)", len(self.definicion["equipos"]))
                    self._precalentar_rango()
                self.reloj.fijar(datetime.fromisoformat(self.api.estado()["ts"]))
            except Exception as e:
                log.warning("planta no disponible todavía: %s", e)
            parar.wait(2.0)

    def _worker_enlace(self, parar: threading.Event) -> None:
        monitor = MonitorEnlace(
            self.config.enlace_proxy,
            self.config.enlace_destino,
            intervalo_ok_s=3.0,
            backoff_base_s=2.0,
            backoff_max_s=6.0,
        )
        while not parar.is_set():
            ok, espera_s = monitor.verificar()
            if ok != self.estado.enlace_ok:
                log.warning(
                    "enlace %s (circuito=%s)",
                    "ARRIBA" if ok else "CAÍDO",
                    monitor.breaker.estado(),
                )
            self.estado.enlace_ok = ok
            parar.wait(espera_s)

    def _reencolar_diferido(
        self,
        entrante: Entrante,
        demora_s: float,
        parar: threading.Event,
        cola: queue.Queue[Entrante] | None = None,
    ) -> None:
        if parar.is_set():
            return
        destino = cola if cola is not None else self.mqtt.entrantes

        def _poner() -> None:
            with self._timers_lock:
                self._timers_reencolado.discard(timer)
            if not parar.is_set():
                try:
                    destino.put_nowait(entrante)
                except queue.Full:
                    log.error("cola de entrada llena al reencolar %s", entrante.topico)

        timer = threading.Timer(demora_s, _poner)
        timer.daemon = True
        with self._timers_lock:
            self._timers_reencolado.add(timer)
        timer.start()

    def _descartar_mqtt_en_journal(self, e: Entrante, motivo: str) -> None:
        self.metricas.incrementar("mqtt_mensajes_fallidos")
        try:
            self.journal.agregar("mqtt_error", {"topico": e.topico, "mid": e.mid, "error": motivo})
        except OSError as j_exc:
            log.warning("no se pudo registrar mensaje fallido en journal: %s", j_exc)
        self.mqtt.acusar(e)

    def _manejar_workflow_no_listo(
        self,
        e: Entrante,
        clave_msg: tuple[str, int],
        parar: threading.Event,
        cola: queue.Queue[Entrante],
    ) -> None:
        if self._workflow_listo.is_set() and not self._workflow_reinicio.is_set():
            intentos = self._intentos_wf_no_listo.get(clave_msg, 0) + 1
            self._intentos_wf_no_listo[clave_msg] = intentos
            limite = max(1, self.config.max_reintentos_workflow_no_listo)
            if intentos >= limite:
                log.error(
                    "mensaje %s (mid=%s) sin checkpoint tras %d reintentos; va a journal y se acusa",
                    e.topico,
                    e.mid,
                    intentos,
                )
                self._intentos_wf_no_listo.pop(clave_msg, None)
                self._descartar_mqtt_en_journal(e, "workflow_sin_checkpoint")
                return
            demora = min(0.25 * (2 ** min(intentos - 1, 3)), 2.0)
        else:
            demora = 0.25
        log.debug("workflow aún no listo para %s; reintento diferido sin acuse", e.topico)
        if cola is self.mqtt.entrantes:
            self._reencolar_diferido(e, demora, parar)
        else:
            self._reencolar_diferido(e, demora, parar, cola)

    def _consumir_cola_mqtt(self, cola: queue.Queue[Entrante], parar: threading.Event) -> None:
        while not parar.is_set():
            try:
                e = cola.get(timeout=0.5)
            except queue.Empty:
                continue
            clave_msg = (e.topico, e.mid)
            try:
                self._procesar_entrante(e)
            except WorkflowAunNoListo:
                self._manejar_workflow_no_listo(e, clave_msg, parar, cola)
                continue
            except Exception as exc:
                intentos = self._intentos_mqtt.get(clave_msg, 0) + 1
                self._intentos_mqtt[clave_msg] = intentos
                if intentos < max(1, self.config.max_reintentos_mqtt):
                    log.exception("falló %s (intento %d); se reintentará", e.topico, intentos)
                    if cola is self.mqtt.entrantes:
                        self._reencolar_diferido(e, 0.5, parar)
                    else:
                        self._reencolar_diferido(e, 0.5, parar, cola)
                    continue
                log.error(
                    "mensaje %s (mid=%s) descartado tras %d intentos (%s); va a journal y se acusa",
                    e.topico,
                    e.mid,
                    intentos,
                    exc,
                )
                self._intentos_mqtt.pop(clave_msg, None)
                self._intentos_wf_no_listo.pop(clave_msg, None)
                self._descartar_mqtt_en_journal(e, str(exc))
                continue
            self._intentos_mqtt.pop(clave_msg, None)
            self._intentos_wf_no_listo.pop(clave_msg, None)
            self.mqtt.acusar(e)

    def _worker_entrada(self, parar: threading.Event) -> None:
        self._consumir_cola_mqtt(self.mqtt.entrantes, parar)

    def _worker_entrada_workflow(self, parar: threading.Event) -> None:
        cola = getattr(self.mqtt, "entrantes_workflow", None)
        if cola is None:
            parar.wait()
            return
        self._consumir_cola_mqtt(cola, parar)

    def _worker_sensores(self, parar: threading.Event) -> None:
        cola = getattr(self.mqtt, "sensores", None)
        if cola is None:
            parar.wait()
            return
        while not parar.is_set():
            try:
                e = cola.get(timeout=0.5)
            except queue.Empty:
                continue
            self._procesar_sensor(e)

    def _worker_recuperacion(self, parar: threading.Event) -> None:
        ultima_purga = 0.0
        while not parar.is_set():
            if self.base.lista.is_set() and time.monotonic() - ultima_purga > 3600:
                ultima_purga = time.monotonic()
                try:
                    borradas = self.base.purgar()
                    borradas_disco = self.fotos.purgar_disco()
                    if any(borradas.values()) or borradas_disco:
                        log.info("retención: filas=%s, fotos_disco=%d", borradas, borradas_disco)
                except Exception:
                    log.exception("falló la purga de retención")
            if self.base.lista.is_set():
                for recuperar in self.recuperadores:
                    try:
                        recuperar()
                    except Exception:
                        log.exception("falló la recuperación del journal")
            parar.wait(5.0)

    def _worker_observabilidad(self, parar: threading.Event) -> None:
        try:
            self._servidor_obs = ServidorObservabilidad(
                self.metricas,
                self.trazador,
                salud_fn=self.salud_snapshot,
                listo_fn=self.listo,
                host=self.config.http_host,
                puerto=self.config.http_puerto,
            )
            log.info("servidor de observabilidad escuchando en :%d", self._servidor_obs.puerto)
            self._servidor_obs.correr(parar)
        except OSError as exc:
            log.warning("no se pudo iniciar servidor HTTP de observabilidad: %s", exc)
            parar.wait()

    # -- entrada ------------------------------------------------------------------------------------

    def _procesar_entrante(self, e: Entrante) -> None:
        if e.topico.startswith("planta/sensores/"):
            self._procesar_sensor(e)
            return
        try:
            datos = json.loads(e.payload)
        except json.JSONDecodeError:
            log.error("payload ilegible en %s; se descarta", e.topico)
            return
        if e.topico == Topicos.RECORRIDAS:
            self._recibir_nota(datos)
        elif e.topico == Topicos.RESPUESTAS:
            self._recibir_respuesta(datos)
        elif e.topico == Topicos.CIERRES:
            self._recibir_cierre(datos)
        elif e.topico == TOPICO_DECISION_PLANIFICADOR:
            self._recibir_decision(datos, DecisionPlanificador, "esperar_decision", rol="planificador")
        elif e.topico == TOPICO_DECISION_SUPERVISOR:
            self._recibir_decision(datos, DecisionSupervisor, "esperar_supervisor", rol="supervisor")
        elif e.topico == TOPICO_DECISION_INSPECTOR:
            self._recibir_decision(datos, DecisionInspector, "esperar_inspector", rol="inspector")

    def _esperar_workflow(self) -> CompiledStateGraph[WorkflowState, None, WorkflowState, WorkflowState]:
        if self.sup.parar.is_set():
            raise WorkflowAunNoListo("La aplicación se está deteniendo")
        if self._workflow_reinicio.is_set():
            raise WorkflowAunNoListo("El checkpointer está reconectando")
        if not self._workflow_listo.is_set():
            raise WorkflowAunNoListo("El workflow está reconectando su checkpointer")
        with self._workflow_lock:
            if self._workflow is None:
                raise WorkflowAunNoListo("El workflow dejó de estar disponible")
            return self._workflow

    def _reserva_disponible(self, equipo: str | None) -> bool:
        try:
            estado = self.api.estado()
        except Exception:
            log.exception("no se pudo consultar la disponibilidad de la bomba de reserva")
            return False
        bombas = estado.get("bombas") if isinstance(estado, dict) else None
        if not isinstance(bombas, list):
            log.warning("la API no informó la lista de bombas")
            return False
        estados = {
            item["tag"]: item["estado"]
            for item in bombas
            if isinstance(item, dict)
            and isinstance(item.get("tag"), str)
            and isinstance(item.get("estado"), str)
        }
        if not estados:
            log.warning("la API informó bombas sin estado válido")
            return False
        if equipo not in estados or estados[equipo] != "marcha":
            return True
        return any(estado_bomba == "parada" for tag, estado_bomba in estados.items() if tag != equipo)

    def _iniciar_workflow(self, evento: EventoSistema, fotos: tuple[str, ...] = ()) -> None:
        if evento.tipo != TipoEvento.escalado:
            return
        orden_id = f"OT-{evento.id}"
        config: RunnableConfig = {"configurable": {"thread_id": orden_id}}
        reserva_disponible = self._reserva_disponible(evento.equipo)
        grafo = self._esperar_workflow()
        with contexto_traza(orden_id), self.trazador.span(orden_id, "workflow.iniciar", equipo=evento.equipo):
            with self._workflow_lock:
                estado = grafo.get_state(config)
                if estado.metadata is not None:
                    log.info("workflow %s ya iniciado; se ignora el Escalado duplicado", orden_id)
                    return
                grafo.invoke(
                    cast(
                        WorkflowState,
                        {
                            "evento": evento.model_dump(mode="json"),
                            "correlation_id": orden_id,
                            "reserva_disponible": reserva_disponible,
                            "fotos": [{"url": url} for url in fotos],
                        },
                    ),
                    config=config,
                )
            self.metricas.incrementar("workflows_iniciados")

    def _encolar_workflow(self, evento: EventoSistema, fotos: tuple[str, ...] = ()) -> None:
        """Deja la ejecución del grafo al worker dedicado, sin retener el worker de diálogo o MQTT."""
        if evento.tipo == TipoEvento.escalado:
            self._workflow_jobs.put((evento, fotos))

    def _reanudar_workflow(
        self,
        orden_id: str,
        respuesta: dict[str, object],
        nodo_esperado: str | tuple[str, ...],
    ) -> None:
        config: RunnableConfig = {"configurable": {"thread_id": orden_id}}
        grafo = self._esperar_workflow()
        try:
            with self._workflow_lock:
                estado = grafo.get_state(config)
                if estado.metadata is None:
                    raise WorkflowAunNoListo(f"thread_id {orden_id} todavía no tiene checkpoint")
                if not estado.next:
                    log.info("se descarta decisión para la orden %s: el workflow ya terminó", orden_id)
                    return
                nodos_esperados = (nodo_esperado,) if isinstance(nodo_esperado, str) else nodo_esperado
                if not any(nodo in estado.next for nodo in nodos_esperados):
                    try:
                        posicion_esperada = min(_ORDEN_WORKFLOW[nodo] for nodo in nodos_esperados)
                        posiciones_actuales = [_ORDEN_WORKFLOW[nodo] for nodo in estado.next]
                    except KeyError as error:
                        raise RuntimeError(f"Nodo de workflow no reconocido: {error.args[0]}") from error
                    if min(posiciones_actuales) < posicion_esperada:
                        raise WorkflowAunNoListo(f"thread_id {orden_id} aún no llegó a {nodos_esperados}")
                    log.warning(
                        "se descarta mensaje obsoleto para la orden %s: espera %s, estado actual %s",
                        orden_id,
                        nodos_esperados,
                        estado.next,
                    )
                    return
                grafo.invoke(Command(resume=respuesta), config=config)
        except psycopg.OperationalError as error:
            self._workflow_reinicio.set()
            raise WorkflowAunNoListo(
                f"PostgreSQL desconectó el checkpointer de la orden {orden_id}"
            ) from error

    def _recibir_decision(
        self,
        datos: dict,
        modelo: type[Decision],
        nodo_esperado: str,
        *,
        rol: str | None = None,
    ) -> None:
        try:
            decision = modelo.model_validate(datos)
        except ValidationError as error:
            log.error("decisión inválida para %s: %s", nodo_esperado, error.errors(include_url=False))
            return
        firma_ok = verificar_firma_decision(
            decision,
            self.config.hitl_hmac_secret,
            rol=rol,
            ventana_s=self.config.hitl_ventana_s,
        )
        replay = False
        if firma_ok and self.config.hitl_hmac_secret and decision.nonce:
            clave_nonce = f"{rol or nodo_esperado}:{decision.orden_id}:{decision.nonce}"
            with self._nonces_lock:
                if clave_nonce in self._nonces_hitl:
                    replay = True
                else:
                    self._nonces_hitl.add(clave_nonce)
        if not firma_ok or replay:
            motivo = "replay de nonce" if replay else "firma/aprobador inválido"
            log.warning(
                "decisión HITL rechazada por %s en %s para %s",
                motivo,
                nodo_esperado,
                decision.orden_id,
            )
            self.metricas.incrementar("hitl_firmas_invalidas")
            self.decisiones.registrar(
                decision.orden_id,
                "hitl_rechazada",
                "local_codigo",
                "hmac",
                resultado={"nodo": nodo_esperado, "aprobador": decision.aprobador, "motivo": motivo},
            )
            return
        self.decisiones.registrar(
            decision.orden_id,
            "hitl",
            "local_codigo",
            "operador_humano",
            resultado={
                "nodo": nodo_esperado,
                "decision": decision.decision,
                "aprobador": decision.aprobador or "anonimo",
                "firmada": bool(self.config.hitl_hmac_secret),
            },
        )
        self._reanudar_workflow(
            decision.orden_id,
            {"decision": decision.decision, "aprobador": decision.aprobador},
            nodo_esperado,
        )

    def _recibir_cierre(self, datos: dict) -> None:
        try:
            cierre = NotaCierre.model_validate(datos)
        except ValidationError as error:
            log.error("NotaCierre inválido: %s", error.errors(include_url=False))
            return
        self._reanudar_workflow(
            cierre.orden_id,
            cierre.model_dump(mode="json"),
            ("esperar_cierre", "esperar_nuevo_cierre"),
        )

    def _emitir_evento(self, evento: EventoSistema) -> bool:
        publicado = self.salida.emitir(evento.id, Topicos.EVENTOS, evento)
        self._encolar_workflow(evento)
        return publicado

    def _precalentar_rango(self) -> None:
        """Trae el rango histórico (45 días) de lo que se dicta en campo, sin frenar el arranque."""
        if self.definicion is None:
            return
        pares = [
            (e["tag"], "presion_descarga" if e["tipo"] == "bomba" else "presion_diferencial")
            for e in self.definicion["equipos"]
            if e["tipo"] in ("bomba", "filtro")
        ]
        threading.Thread(
            target=self.rango.precalentar, args=(pares,), name="rango-historico", daemon=True
        ).start()

    def _estado_de_equipo(self, tag: str) -> str | None:
        """Estado de la bomba (marcha, parada, mantenimiento, disparo) de /api/estado, con caché de 10 s."""
        with self._estados_lock:
            t, estados = self._estados_equipo
            if time.monotonic() - t > 10.0:
                try:
                    estados = {b["tag"]: b["estado"] for b in self.api.estado().get("bombas", [])}
                    self._estados_equipo = (time.monotonic(), estados)
                except Exception:
                    log.warning("no se pudo consultar el estado de los equipos; se usa el último conocido")
                    if estados:
                        self._estados_equipo = (time.monotonic(), estados)
            return estados.get(tag)

    def _procesar_sensor(self, e: Entrante) -> None:
        if self.definicion is None:
            return
        try:
            with self._sensores_lock:
                if self._detector_sensores is None:
                    self._detector_sensores = DetectorSostenido.desde_definicion(
                        self.definicion,
                        self._estado_de_equipo,
                        self._emitir_evento,
                        tendencia=self.tendencia.describir,
                        historian=self.api.historian,
                    )
                self._detector_sensores.procesar(json.loads(e.payload))
        except Exception:
            log.exception("falló el procesamiento de una lectura de sensor")

    def es_vieja(self, ts: datetime) -> bool:
        """Resto de un escenario anterior: usa el reloj cacheado (consulta HTTP solo si es desconocido)."""
        if not self.reloj.conocido():
            try:
                self.reloj.fijar(datetime.fromisoformat(self.api.estado()["ts"]))
            except (httpx.HTTPError, OSError, ValueError, KeyError):
                log.warning("no se pudo consultar el reloj de la planta; se omite descarte por edad")
        if not self.reloj.conocido():
            return False
        return abs(self.reloj.ahora() - ts) > timedelta(hours=self.config.nota_vieja_horas)

    def _recibir_nota(self, datos: dict) -> None:
        try:
            nota = NotaRecorrida.model_validate(datos)
        except ValidationError as e:
            log.error("nota inválida descartada: %s", e.errors(include_url=False))
            return
        with contexto_traza(nota.id):
            if self.es_vieja(nota.ts):
                log.warning(
                    "nota %s descartada: ts=%s está a más de %s h del reloj de la planta (%s)",
                    nota.id,
                    nota.ts.isoformat(),
                    self.config.nota_vieja_horas,
                    self.reloj.ahora().isoformat(),
                )
                return
            if self.guardar_nota(nota):
                self.metricas.incrementar("notas_recibidas")
                self.fotos.encolar(nota.id, nota.fotos)  # se descargan en su propio hilo
                self.al_recibir_nota(nota)
            else:
                self.metricas.incrementar("notas_duplicadas")
                log.info("nota %s repetida (entrega duplicada del broker); ya estaba guardada", nota.id)

    def guardar_nota(self, nota: NotaRecorrida) -> bool:
        """Guarda la nota. Con la base caída queda en el journal local con fsync (y cuenta como guardada)."""
        try:
            return self.base.registrar_nota(nota.id, nota.ts, nota.recorrida_id, nota.audio_url, nota.fotos)
        except (psycopg.Error, OSError, ValueError) as e:
            log.warning("base caída al guardar %s (%s); queda en el journal", nota.id, e)
            self.journal.agregar("nota", json.loads(nota.model_dump_json()))
            return True

    def _recibir_respuesta(self, datos: dict) -> None:
        try:
            resp = RespuestaOperador.model_validate(datos)
        except ValidationError as e:
            log.error("respuesta inválida descartada: %s", e.errors(include_url=False))
            return
        try:
            nueva = self.base.registrar_respuesta(resp.id, resp.mensaje_id, resp.ts, resp.texto)
        except (psycopg.Error, OSError, ValueError) as e:
            log.warning("base caída al guardar la respuesta %s (%s); queda en el journal", resp.id, e)
            self.journal.agregar("respuesta", json.loads(resp.model_dump_json()))
            nueva = True
        if nueva:
            self.al_recibir_respuesta(resp)

    def recuperar_journal_notas(self) -> None:
        """Importa a la base las notas y respuestas que quedaron en el journal con la base caída."""

        def _importar(r: dict) -> None:
            if r["tipo"] == "nota":
                n = NotaRecorrida.model_validate(r["datos"])
                self.base.registrar_nota(n.id, n.ts, n.recorrida_id, n.audio_url, n.fotos)
            else:
                x = RespuestaOperador.model_validate(r["datos"])
                self.base.registrar_respuesta(x.id, x.mensaje_id, x.ts, x.texto)

        importados = self.journal.procesar({"nota", "respuesta"}, _importar)
        if importados:
            log.info("journal: %d registros importados a la base", importados)

    # -- ciclo de vida ------------------------------------------------------------------------------

    def _advertir_seguridad_config(self) -> None:
        if "sistema:sistema@" in self.config.database_url:  # pragma: allowlist secret
            log.warning("seguridad: DATABASE_URL usa contraseña por defecto de desarrollo")
        if not self.config.hitl_hmac_secret:
            log.warning("seguridad: HITL_HMAC_SECRET vacío; decisiones HITL MQTT sin verificación HMAC")

    def correr(self) -> None:
        self._advertir_seguridad_config()
        self.recuperadores += [self.recuperar_journal_notas, self.salida.recuperar]
        self.mqtt.arrancar()
        # El latido va primero y en su propio hilo: nada de lo demás puede demorarlo.
        self.sup.lanzar("latido", self.latido.correr)
        if self.config.http_puerto > 0:
            self.sup.lanzar("observabilidad", self._worker_observabilidad)
        self.sup.lanzar("base", self._worker_base)
        self.sup.lanzar("workflow", self._worker_workflow)
        self.sup.lanzar("reloj", self._worker_reloj)
        self.sup.lanzar("enlace", self._worker_enlace)
        self.sup.lanzar("entrada", self._worker_entrada)
        self.sup.lanzar("entrada-workflow", self._worker_entrada_workflow)
        self.sup.lanzar("sensores", self._worker_sensores)
        for i in (1, 2):  # dos plazas de seguridad en el ASR: una nota insegura no espera a otra en curso
            self.sup.lanzar(f"pipeline-seguridad-{i}", self.pipeline.correr_seguridad)
        self.sup.lanzar("fotos", self.fotos.correr)
        self.sup.lanzar("pipeline", self.pipeline.correr)
        self.sup.lanzar("dialogo", self.dialogo.correr)
        self.sup.lanzar("sincronizacion", self.sync.correr)
        self.sup.lanzar("recuperacion", self._worker_recuperacion)
        self.sup.parar.wait()
        with self._timers_lock:
            for timer in list(self._timers_reencolado):
                timer.cancel()
            self._timers_reencolado.clear()
        self.sup.detener()
        self.mqtt.detener()
        self.api.close()
        self.asr.close()
        self.base.cerrar()


def main() -> None:
    config = Config.desde_entorno()
    configurar_logging(config.log_formato)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    agente = Agente(config)
    for senal in (signal.SIGTERM, signal.SIGINT):
        signal.signal(senal, lambda *_: agente.sup.parar.set())
    log.info("arrancando el sistema de %s", config.sistema)
    agente.correr()
