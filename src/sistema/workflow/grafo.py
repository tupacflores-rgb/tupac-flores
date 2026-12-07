"""Grafo del ciclo de vida de órdenes de mantenimiento."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import interrupt
from planta_contrato import (
    EstadoOrden,
    NotaCierre,
    OrdenSistema,
    Topicos,
)
from planta_contrato import (
    Repuesto as RepuestoSistema,
)

from ..conocimiento.corpus import cargar as cargar_corpus
from ..conocimiento.recuperador import Recuperador
from ..control.auditoria import RegistroDecisiones
from ..herramientas.catalogo import (
    CatalogoTareas,
    EntradaCatalogoTareas,
    EntradaInventario,
    Inventario,
    cargar_materiales,
)
from ..integraciones.asr import ClienteAsr
from ..integraciones.vision import ClienteVision, HallazgoVisual
from ..router import RouterModelos
from ..seguridad.inyeccion import REPUESTOS_BLOQUEADOS_INYECCION, detectar_inyeccion
from .analisis import (
    TAREA_NO_ESTANDAR,
    _analisis_basico,
    _clasificar_por_texto,
    _enriquecer_con_historial,
    _evento_dict,
    _hay_dano_estructural_grave,
    _normalizar,
    _obtener_historial_seguro,
    _tareas_basicas,
)
from .certificacion import (
    calcular_monto_habilita,
    cargar_precios_contrato,
    cargar_precios_por_lista,
    lista_contractual_para_fecha,
)
from .cierre import _cantidad_cierre_antes_de, _diferencias_cierre, _extraer_cierre
from .modelos import (
    AnalisisEscalado,
    AnalizadorEscalado,
    AsignarNumeroHabilita,
    BuscarOrdenAbierta,
    CausaEscalado,
    CierreValidado,
    DescargarAudio,
    DescargarImagen,
    DiferenciaCierre,
    ObtenerHistorialOrdenes,
    RecuperadorProtocol,
    RegistrarEstadoOrden,
    RepuestoCierre,
    ResultadoRevision,
    SalidaWorkflow,
    WorkflowState,
)
from .reglas import EvaluacionAprobacion, OrdenBorrador, RepuestoOrden, evaluar_aprobacion

__all__ = [
    "MAX_REINTENTOS_REVISION",
    "TAREA_NO_ESTANDAR",
    "AnalisisEscalado",
    "CausaEscalado",
    "CierreValidado",
    "DiferenciaCierre",
    "RepuestoCierre",
    "ResultadoRevision",
    "WorkflowState",
    "_analisis_basico",
    "_cantidad_cierre_antes_de",
    "_clasificar_por_texto",
    "_diferencias_cierre",
    "_enriquecer_con_historial",
    "_extraer_cierre",
    "_hay_dano_estructural_grave",
    "_normalizar",
    "_tareas_basicas",
    "calcular_monto_habilita",
    "cargar_precios_contrato",
    "construir_grafo",
    "grafo_con_postgres",
    "validar_citas",
    "validar_repuestos",
]

log = logging.getLogger("sistema.workflow")

MAX_REINTENTOS_REVISION = 2


def validar_citas(citas: list[str], evidencia_rag: list[dict[str, object]]) -> list[str]:
    """Devuelve errores para citas ausentes en la evidencia recuperada o marcadas como no vigentes."""
    if not citas:
        return ["El análisis no contiene citas recuperadas."]
    vigencia_por_cita: dict[str, bool] = {}
    for evidencia in evidencia_rag:
        cita = evidencia.get("cita")
        if isinstance(cita, str):
            vigente = evidencia.get("vigente", True) is not False
            vigencia_por_cita[cita] = vigencia_por_cita.get(cita, False) or vigente
    errores: list[str] = []
    for cita in citas:
        if cita not in vigencia_por_cita:
            errores.append(f"La cita {cita} no está en la evidencia RAG recuperada.")
        elif not vigencia_por_cita[cita]:
            errores.append(f"La cita {cita} corresponde a un documento no vigente.")
    return errores


def validar_repuestos(orden: OrdenBorrador, equipo: str, lista_materiales: dict[str, list[str]]) -> list[str]:
    """Devuelve los repuestos de la orden que no pertenecen a la lista del equipo."""
    permitidos = lista_materiales.get(equipo)
    if permitidos is None:
        return [f"El equipo {equipo} no tiene lista de materiales."]
    if not isinstance(permitidos, list) or any(not isinstance(codigo, str) for codigo in permitidos):
        raise ValueError(f"Lista de materiales inválida para {equipo}")
    return [
        f"El repuesto {repuesto.codigo} no figura en la lista de materiales de {equipo}."
        for repuesto in orden.repuestos
        if repuesto.codigo not in permitidos
    ]


def _codigos_validos_equipo(materiales: dict, equipo: str) -> set[str]:
    estandar = {
        str(t["codigo"])
        for t in materiales.get("tareas_estandar", [])
        if isinstance(t, dict) and equipo in t.get("equipos", [])
    }
    no_estandar = {str(t["codigo"]) for t in materiales.get("tareas_no_estandar", []) if isinstance(t, dict)}
    return estandar | no_estandar | {TAREA_NO_ESTANDAR}


def _sanitizar_y_detectar_inyeccion(
    resumen: str,
    texto_contexto: str,
    evidencia: list[dict[str, object]],
    historial: list[dict[str, object]],
) -> tuple[str, list[str]]:
    res_seg = detectar_inyeccion(resumen)
    ctx_seg = detectar_inyeccion(texto_contexto)
    patrones: set[str] = set(res_seg.patrones) | set(ctx_seg.patrones)
    for item in evidencia:
        patrones.update(detectar_inyeccion(str(item.get("texto") or "")).patrones)
    for item in historial:
        patrones.update(
            detectar_inyeccion(f"{item.get('aviso') or ''} {item.get('trabajo_realizado') or ''}").patrones
        )
    return ctx_seg.texto_sanitizado, sorted(patrones)


def _nodo_analizar_escalado(
    recuperador: RecuperadorProtocol,
    analizador: AnalizadorEscalado | None,
    obtener_historial_ordenes: ObtenerHistorialOrdenes | None = None,
    router: RouterModelos | None = None,
    materiales: dict | None = None,
) -> Callable[[WorkflowState], dict[str, Any]]:
    def analizar(state: WorkflowState) -> dict[str, Any]:
        evento = _evento_dict(state.get("evento"))
        equipo = evento.get("equipo")
        resumen = evento.get("resumen")
        if not isinstance(equipo, str) or not equipo or not isinstance(resumen, str) or not resumen:
            raise ValueError("El Evento Escalado requiere equipo y resumen")

        visuales = state.get("hallazgos_visuales", [])
        detalles_visuales = [
            " ".join(
                str(hallazgo.get(campo, ""))
                for campo in ("objeto", "descripcion", "severidad")
                if hallazgo.get(campo)
            )
            for hallazgo in visuales
            if isinstance(hallazgo, dict)
        ]
        texto_contexto = " ".join([resumen, *detalles_visuales])
        ctx_pre = detectar_inyeccion(texto_contexto)
        resultados = recuperador.buscar(ctx_pre.texto_sanitizado, k=5, equipo=equipo)
        evidencia = [
            {
                "cita": resultado.cita,
                "titulo": resultado.fragmento.titulo,
                "texto": resultado.fragmento.texto[:1200],
                "puntaje": resultado.puntaje,
                "vigente": getattr(resultado.fragmento, "vigente", True),
            }
            for resultado in resultados
        ]
        historial = _obtener_historial_seguro(obtener_historial_ordenes, equipo)
        texto_sanitizado, inyecciones = _sanitizar_y_detectar_inyeccion(
            resumen, texto_contexto, evidencia, historial
        )
        revision_previa = state.get("revision")
        errores_raw = revision_previa.get("errores") if isinstance(revision_previa, dict) else None
        errores_previos = [str(e) for e in errores_raw] if isinstance(errores_raw, list) else []

        origen_analisis = "local"
        if analizador is None and router is not None:
            codigos_validos = _codigos_validos_equipo(materiales, equipo) if materiales is not None else None
            correlation_id = str(state.get("correlation_id") or f"OT-{evento.get('id', '?')}")
            tareas_base = set(_tareas_basicas(texto_sanitizado, equipo))

            def _fallback_local() -> tuple[dict[str, object], list[dict[str, object]]]:
                base = _analisis_basico(evidencia, texto_sanitizado, equipo)
                ev_local = evidencia
                if historial:
                    base, ev_local = _enriquecer_con_historial(
                        base, evidencia, texto_sanitizado, equipo, historial
                    )
                return base.model_dump(mode="python"), ev_local

            propuesta, evidencia = router.analizar_escalado(
                evento,
                evidencia,
                texto_contexto=texto_contexto,
                equipo=equipo,
                historial=historial,
                fallback_fn=_fallback_local,
                codigos_validos=codigos_validos,
                correlation_id=correlation_id,
                materiales=materiales,
                errores_previos=errores_previos or None,
                tareas_base_sintoma=tareas_base,
            )
            analisis = AnalisisEscalado.model_validate(propuesta)
            origen_analisis = router.ultimo_origen
        else:
            propuesta_local: object = (
                analizador(evento, evidencia)
                if analizador is not None
                else _analisis_basico(evidencia, texto_sanitizado, equipo)
            )
            analisis = AnalisisEscalado.model_validate(propuesta_local)
            if analizador is None and historial:
                analisis, evidencia = _enriquecer_con_historial(
                    analisis, evidencia, texto_sanitizado, equipo, historial
                )
        return {
            "analisis": analisis.model_dump(mode="python"),
            "evidencia_rag": evidencia,
            "historial_ordenes": historial,
            "inyeccion_detectada": inyecciones,
            "origen_analisis": origen_analisis,
            "errores_revision_previa": errores_previos,
        }

    return analizar


def _nodo_analizar_fotos(
    cliente_vision: ClienteVision | None,
    descargar_imagen: DescargarImagen | None,
    router: RouterModelos | None = None,
) -> Callable[[WorkflowState], dict[str, Any]]:
    def analizar(state: WorkflowState) -> dict[str, Any]:
        fotos = state.get("fotos", [])
        if not isinstance(fotos, list) or any(not isinstance(foto, dict) for foto in fotos):
            raise ValueError("fotos debe ser una lista de objetos con URL")

        correlation_id = str(state.get("correlation_id") or "?")
        hallazgos: list[dict[str, object]] = []
        for foto in fotos:
            url = foto.get("url")
            if not isinstance(url, str) or not url:
                raise ValueError("Cada foto del evento requiere una URL")
            hallazgo = _analizar_una_foto(url, correlation_id, cliente_vision, descargar_imagen, router)
            hallazgos.append(hallazgo.model_dump(mode="json"))
        return {"hallazgos_visuales": hallazgos}

    return analizar


def _analizar_una_foto(
    url: str,
    correlation_id: str,
    cliente_vision: ClienteVision | None,
    descargar_imagen: DescargarImagen | None,
    router: RouterModelos | None,
) -> HallazgoVisual:
    if router is not None and descargar_imagen is not None:
        try:
            imagen = descargar_imagen(url)
            return router.analizar_imagen(imagen, url=url, correlation_id=correlation_id)
        except Exception as exc:
            log.exception("falló el análisis visual de %s", url)
            return HallazgoVisual(estado="pendiente", severidad="desconocida", error=type(exc).__name__)
    if cliente_vision is None or descargar_imagen is None:
        error = "cliente_vision_no_configurado" if cliente_vision is None else "descargador_no_configurado"
        log.warning("análisis visual pendiente para %s: %s", url, error)
        return HallazgoVisual(estado="pendiente", severidad="desconocida", error=error)
    try:
        imagen = descargar_imagen(url)
        return cliente_vision.analizar_imagen(imagen)
    except Exception as exc:
        log.exception("falló el análisis visual de %s", url)
        return HallazgoVisual(estado="pendiente", severidad="desconocida", error=type(exc).__name__)


def _resolver_tarea_catalogo(
    codigo: str, equipo: str, estandar: list[dict], no_estandar: list[dict]
) -> dict[str, object]:
    candidatas = [t for t in estandar if t["codigo"] == codigo and equipo in t.get("equipos", [])]
    if not candidatas:
        candidatas = [t for t in no_estandar if t["codigo"] == codigo]
    if not candidatas and codigo == TAREA_NO_ESTANDAR:
        candidatas = [{"codigo": TAREA_NO_ESTANDAR, "detiene": False, "ejecutor": "propio", "repuestos": []}]
    if len(candidatas) != 1:
        raise ValueError(f"La tarea {codigo} no existe o no aplica al equipo {equipo}")
    return candidatas[0]


def _nodo_redactar_orden(materiales: dict) -> Callable[[WorkflowState], dict[str, Any]]:
    def redactar(state: WorkflowState) -> dict[str, Any]:
        evento = _evento_dict(state.get("evento"))
        equipo, evento_id = evento.get("equipo"), evento.get("id")
        if not isinstance(equipo, str) or not equipo or not isinstance(evento_id, str) or not evento_id:
            raise ValueError("El Evento Escalado requiere id y equipo")
        orden_id = f"OT-{evento_id}"
        correlation_id = state.get("correlation_id")
        if correlation_id is not None and correlation_id != orden_id:
            raise ValueError("correlation_id debe coincidir con el orden_id derivado del evento")
        reserva = state.get("reserva_disponible")
        if not isinstance(reserva, bool):
            raise ValueError("El estado requiere reserva_disponible")

        analisis = AnalisisEscalado.model_validate(state.get("analisis"))
        catalogo = CatalogoTareas(materiales).ejecutar(EntradaCatalogoTareas())
        inventario = Inventario(materiales).ejecutar(EntradaInventario(equipo=equipo))
        tareas = [
            _resolver_tarea_catalogo(codigo, equipo, catalogo["estandar"], catalogo["no_estandar"])
            for codigo in dict.fromkeys(analisis.tareas_sugeridas)
        ]

        cantidades: dict[str, int] = {}
        detiene = False
        ejecutores: set[str] = set()
        for tarea in tareas:
            repuestos_tarea = tarea.get("repuestos")
            if isinstance(repuestos_tarea, list):
                for repuesto in repuestos_tarea:
                    item = RepuestoOrden.model_validate(repuesto)
                    cantidades[item.codigo] = cantidades.get(item.codigo, 0) + item.cantidad
            detencion, ejecutor = tarea.get("detiene"), tarea.get("ejecutor")
            if not isinstance(detencion, bool) or ejecutor not in {"propio", "contratista"}:
                raise ValueError(f"El catálogo de tareas tiene datos incompletos para {tarea['codigo']}")
            detiene = detiene or detencion
            ejecutores.add(ejecutor)

        for item in analisis.repuestos_sugeridos:
            cantidades[item.codigo] = cantidades.get(item.codigo, 0) + item.cantidad

        orden = OrdenBorrador(
            orden_id=orden_id,
            tareas=[str(tarea["codigo"]) for tarea in tareas],
            detiene_equipo=detiene,
            reduce_inyeccion=detiene and not reserva,
            ejecutor="contratista" if "contratista" in ejecutores else "propio",
            repuestos=[RepuestoOrden(codigo=c, cantidad=cant) for c, cant in cantidades.items()],
            evento_ids=[evento_id],
        )
        return {
            "orden": orden.model_dump(mode="python"),
            "correlation_id": orden_id,
            "catalogo_tareas": catalogo,
            "inventario": inventario,
            "ejecutor": orden.ejecutor,
        }

    return redactar


def _nodo_revisar_orden(materiales: dict) -> Callable[[WorkflowState], dict[str, Any]]:
    def revisar(state: WorkflowState) -> dict[str, Any]:
        evento = _evento_dict(state.get("evento"))
        equipo = evento.get("equipo")
        if not isinstance(equipo, str) or not equipo:
            raise ValueError("El Evento Escalado requiere equipo")

        analisis = AnalisisEscalado.model_validate(state.get("analisis"))
        orden = OrdenBorrador.model_validate(state.get("orden"))
        evidencia = state.get("evidencia_rag", [])
        if not isinstance(evidencia, list) or any(not isinstance(item, dict) for item in evidencia):
            raise ValueError("evidencia_rag debe ser una lista de fragmentos")
        errores = validar_citas(analisis.citas, evidencia)
        errores.extend(validar_repuestos(orden, equipo, materiales["lista_materiales"]))
        citas_disponibles = {item.get("cita") for item in evidencia}
        repuestos_permitidos = set(materiales["lista_materiales"].get(equipo, []))
        revision = ResultadoRevision(
            valida=not errores,
            errores=errores,
            citas_validas=[cita for cita in analisis.citas if cita in citas_disponibles],
            repuestos_validos=[r.codigo for r in orden.repuestos if r.codigo in repuestos_permitidos],
        )
        reintentos = state.get("reintentos_revision", 0)
        if isinstance(reintentos, bool) or not isinstance(reintentos, int) or reintentos < 0:
            raise ValueError("reintentos_revision debe ser un entero no negativo")
        if not revision.valida:
            reintentos += 1
        return {
            "revision": revision.model_dump(mode="python"),
            "resultado_revision": "valida" if revision.valida else "invalida",
            "reintentos_revision": reintentos,
        }

    return revisar


def _repuestos_bloqueados_no_justificados(state: WorkflowState, orden: OrdenBorrador) -> frozenset[str]:
    if not state.get("inyeccion_detectada"):
        return frozenset()
    return frozenset(r.codigo for r in orden.repuestos if r.codigo in REPUESTOS_BLOQUEADOS_INYECCION)


def _nodo_evaluar_aprobacion(
    buscar_orden_abierta: BuscarOrdenAbierta | None = None,
    registro_decisiones: RegistroDecisiones | None = None,
) -> Callable[[WorkflowState], dict[str, Any]]:
    def evaluar(state: WorkflowState) -> dict[str, Any]:
        orden = OrdenBorrador.model_validate(state.get("orden"))
        inventario = state.get("inventario")
        catalogo_tareas = state.get("catalogo_tareas")
        reserva = state.get("reserva_disponible")
        if not isinstance(inventario, dict) or not isinstance(catalogo_tareas, dict):
            raise ValueError("El estado requiere inventario y catalogo_tareas")
        if not isinstance(reserva, bool):
            raise ValueError("El estado requiere reserva_disponible")

        raw_evento = state.get("evento")
        evento = _evento_dict(raw_evento) if raw_evento is not None else {}
        equipo_raw = evento.get("equipo")
        equipo = equipo_raw if isinstance(equipo_raw, str) and equipo_raw else None
        alerta_inyeccion = bool(state.get("inyeccion_detectada"))

        evaluacion: EvaluacionAprobacion = evaluar_aprobacion(
            orden,
            inventario,
            catalogo_tareas,
            reserva,
            dano_estructural_grave=_hay_dano_estructural_grave(state),
            equipo=equipo,
            alerta_inyeccion=alerta_inyeccion,
            repuestos_bloqueados_no_justificados=_repuestos_bloqueados_no_justificados(state, orden),
        )
        salida_estado: dict[str, object] = {
            "evaluacion_aprobacion": evaluacion.model_dump(mode="python"),
            "aprobada_por_reglas": evaluacion.aprobada,
            "motivo_pendiente": "; ".join(evaluacion.motivos),
        }
        if buscar_orden_abierta is not None and equipo:
            try:
                existente = buscar_orden_abierta(equipo, orden.tareas, orden.orden_id)
            except Exception as exc:
                log.warning("no se pudo verificar órdenes abiertas para %s: %s", orden.orden_id, exc)
                existente = None
            if existente:
                log.info("se omite orden duplicada %s; ya existe orden abierta %s", orden.orden_id, existente)
                salida_estado["orden_duplicada_de"] = existente
        if registro_decisiones is not None:
            registro_decisiones.registrar(
                orden.orden_id,
                "aprobacion",
                "local_codigo",
                "determinista",
                tools=[
                    {"name": "catalogo_tareas", "args": {"tareas": orden.tareas}},
                    {"name": "inventario", "args": {"equipo": equipo}},
                ],
                resultado={
                    "aprobada": evaluacion.aprobada,
                    "motivos": evaluacion.motivos,
                    "duplicada_de": salida_estado.get("orden_duplicada_de"),
                    "inyeccion_detectada": state.get("inyeccion_detectada", []),
                },
            )
        return salida_estado

    return evaluar


def _nodo_esperar_decision(state: WorkflowState) -> dict[str, Any]:
    motivo = state.get("motivo_pendiente")
    if not isinstance(motivo, str) or not motivo:
        raise ValueError("esperar_decision requiere motivo_pendiente")

    respuesta = interrupt({"motivo_pendiente": motivo})
    if not isinstance(respuesta, dict):
        raise ValueError("La decisión del planificador debe ser un objeto")
    decision = respuesta.get("decision")
    if decision not in ("aprobada", "rechazada"):
        raise ValueError("La decisión debe ser 'aprobada' o 'rechazada'")
    salida: dict[str, object] = {"decision_planificador": decision}
    if isinstance(respuesta.get("aprobador"), str) and respuesta["aprobador"]:
        salida["aprobador_planificador"] = respuesta["aprobador"]
    return salida


def _nodo_esperar_supervisor(state: WorkflowState) -> dict[str, Any]:
    respuesta = interrupt(
        {"orden": state.get("orden"), "diferencias_cierre": state.get("diferencias_cierre", [])}
    )
    if not isinstance(respuesta, dict) or respuesta.get("decision") != "cerrar":
        raise ValueError("El supervisor debe responder con {'decision': 'cerrar'}")
    salida: dict[str, object] = {"decision_supervisor": "cerrar"}
    if isinstance(respuesta.get("aprobador"), str) and respuesta["aprobador"]:
        salida["aprobador_supervisor"] = respuesta["aprobador"]
    return salida


def _nodo_esperar_inspector(state: WorkflowState) -> dict[str, Any]:
    respuesta = interrupt(
        {"orden": state.get("orden"), "diferencias_cierre": state.get("diferencias_cierre", [])}
    )
    if not isinstance(respuesta, dict):
        raise ValueError("La decisión del inspector debe ser un objeto")
    decision = respuesta.get("decision")
    if decision not in ("certificar", "observar"):
        raise ValueError("La decisión del inspector debe ser 'certificar' u 'observar'")
    salida: dict[str, object] = {"decision_inspector": decision}
    if isinstance(respuesta.get("aprobador"), str) and respuesta["aprobador"]:
        salida["aprobador_inspector"] = respuesta["aprobador"]
    return salida


def _nodo_esperar_cierre(state: WorkflowState) -> dict[str, Any]:
    orden_id = state.get("correlation_id")
    if not isinstance(orden_id, str) or not orden_id:
        raise ValueError("esperar_cierre requiere correlation_id")

    respuesta = interrupt({"orden_id": orden_id})
    cierre = NotaCierre.model_validate(respuesta)
    if cierre.orden_id != orden_id:
        raise ValueError("El NotaCierre recibido no corresponde a esta orden")
    return {"cierre": cierre.model_dump(mode="json")}


def _nodo_interpretar_cierre(
    cliente_asr: ClienteAsr | None,
    descargar_audio: DescargarAudio | None,
) -> Callable[[WorkflowState], dict[str, Any]]:
    def interpretar(state: WorkflowState) -> dict[str, Any]:
        nota = NotaCierre.model_validate(state.get("cierre"))
        transcripcion = ""
        advertencias: list[str] = []
        if nota.audio_url:
            if cliente_asr is None or descargar_audio is None:
                raise RuntimeError(
                    "interpretar_cierre requiere cliente_asr y descargar_audio "
                    "para procesar NotaCierre.audio_url"
                )
            audio = descargar_audio(nota.audio_url)
            if not audio:
                raise ValueError(f"El audio del cierre {nota.id} está vacío")
            transcripcion = cliente_asr.transcribir(audio).texto
            if not transcripcion.strip():
                advertencias.append(f"El ASR no produjo texto para el cierre {nota.id}.")
        else:
            advertencias.append(
                "NotaCierre no contiene audio_url; no se pudieron extraer tareas ni repuestos."
            )

        catalogo_tareas = state.get("catalogo_tareas")
        inventario = state.get("inventario")
        if not isinstance(catalogo_tareas, dict) or not isinstance(inventario, dict):
            raise ValueError("El estado requiere catalogo_tareas e inventario para interpretar el cierre")
        cierre = _extraer_cierre(nota, transcripcion, catalogo_tareas, inventario, advertencias)
        return {"cierre_validado": cierre.model_dump(mode="json")}

    return interpretar


def _nodo_comparar_cierre(state: WorkflowState) -> dict[str, Any]:
    orden = OrdenSistema.model_validate(state.get("orden_sistema"))
    cierre = CierreValidado.model_validate(state.get("cierre_validado"))
    if orden.id != cierre.orden_id:
        raise ValueError("El cierre no corresponde a la OrdenSistema aprobada")
    diferencias = _diferencias_cierre(orden, cierre)
    return {"diferencias_cierre": [diferencia.model_dump(mode="python") for diferencia in diferencias]}


def _crear_nodo_comparar_cierre(
    registro_decisiones: RegistroDecisiones | None = None,
) -> Callable[[WorkflowState], dict[str, Any]]:
    def comparar(state: WorkflowState) -> dict[str, Any]:
        salida = _nodo_comparar_cierre(state)
        if registro_decisiones is not None:
            orden = OrdenSistema.model_validate(state.get("orden_sistema"))
            diferencias = salida.get("diferencias_cierre")
            n_dif = len(diferencias) if isinstance(diferencias, list) else 0
            registro_decisiones.registrar(
                orden.id,
                "cierre",
                "local_codigo",
                "determinista",
                resultado={"diferencias": n_dif},
            )
        return salida

    return comparar


def _orden_sistema_desde_borrador(
    state: WorkflowState,
    estado: EstadoOrden,
    motivo: str | None = None,
    ahora_fn: Callable[[], datetime] | None = None,
) -> OrdenSistema:
    orden_borrador = OrdenBorrador.model_validate(state.get("orden"))
    evento = _evento_dict(state.get("evento"))
    equipo = evento.get("equipo")
    if not isinstance(equipo, str) or not equipo:
        raise ValueError("El Evento Escalado requiere equipo para publicar la orden")
    ts = ahora_fn() if ahora_fn is not None else datetime.now(UTC)
    return OrdenSistema(
        id=orden_borrador.orden_id,
        ts=ts,
        estado=estado,
        equipo=equipo,
        evento_ids=orden_borrador.evento_ids,
        tareas=orden_borrador.tareas,
        detiene_equipo=orden_borrador.detiene_equipo,
        reduce_inyeccion=orden_borrador.reduce_inyeccion,
        ejecutor="propio" if orden_borrador.ejecutor == "propio" else "Servipat",
        repuestos=[
            RepuestoSistema(codigo=repuesto.codigo, cantidad=float(repuesto.cantidad))
            for repuesto in orden_borrador.repuestos
        ],
        motivo=motivo,
    )


def _orden_con_estado(
    orden: OrdenSistema,
    estado: EstadoOrden,
    motivo: str | None = None,
    ahora_fn: Callable[[], datetime] | None = None,
) -> OrdenSistema:
    ts = ahora_fn() if ahora_fn is not None else datetime.now(UTC)
    datos = orden.model_dump(mode="python")
    datos.update({"estado": estado, "motivo": motivo, "ts": ts})
    return OrdenSistema.model_validate(datos)


def _emitir_estado_orden(
    salida: SalidaWorkflow | None,
    orden: OrdenSistema,
    clave: str,
    registrar_estado_orden: RegistrarEstadoOrden | None = None,
) -> bool:
    if registrar_estado_orden is not None:
        try:
            registrar_estado_orden(orden.id, orden.equipo, orden.tareas, orden.estado.value)
        except Exception as exc:
            log.warning("no se pudo registrar el estado de %s (%s): %s", orden.id, orden.estado.value, exc)
    if salida is None:
        log.warning("No se emite la orden %s (%s): no se inyectó Salida", orden.id, clave)
        return False
    emitida = salida.emitir(f"{orden.id}:{clave}", Topicos.ORDENES, orden)
    if not emitida:
        log.warning("OrdenSistema %s (%s) quedó pendiente en la cola de salida", orden.id, clave)
    return emitida


def _nodo_guardar_pendiente(
    salida: SalidaWorkflow | None,
    registrar_estado_orden: RegistrarEstadoOrden | None = None,
    ahora_fn: Callable[[], datetime] | None = None,
) -> Callable[[WorkflowState], dict[str, Any]]:
    def guardar(state: WorkflowState) -> dict[str, Any]:
        motivo = state.get("motivo_pendiente")
        if not isinstance(motivo, str) or not motivo:
            raise ValueError("guardar_pendiente requiere motivo_pendiente")
        orden = _orden_sistema_desde_borrador(state, EstadoOrden.pendiente, motivo, ahora_fn=ahora_fn)
        emitida = _emitir_estado_orden(salida, orden, "pendiente", registrar_estado_orden)
        return {"orden_sistema": orden.model_dump(mode="json"), "orden_emitida": emitida}

    return guardar


def _nodo_guardar_aprobada(
    salida: SalidaWorkflow | None,
    registrar_estado_orden: RegistrarEstadoOrden | None = None,
    ahora_fn: Callable[[], datetime] | None = None,
) -> Callable[[WorkflowState], dict[str, Any]]:
    def guardar(state: WorkflowState) -> dict[str, Any]:
        if state.get("aprobada_por_reglas") is not True and state.get("decision_planificador") != "aprobada":
            raise ValueError("guardar_aprobada requiere aprobación de reglas o del planificador")
        orden = _orden_sistema_desde_borrador(state, EstadoOrden.aprobada, motivo=None, ahora_fn=ahora_fn)
        emitida = _emitir_estado_orden(salida, orden, "aprobada", registrar_estado_orden)
        return {"orden_sistema": orden.model_dump(mode="json"), "orden_emitida": emitida}

    return guardar


def _nodo_rechazar_orden(
    salida: SalidaWorkflow | None,
    registrar_estado_orden: RegistrarEstadoOrden | None = None,
    ahora_fn: Callable[[], datetime] | None = None,
) -> Callable[[WorkflowState], dict[str, Any]]:
    def guardar(state: WorkflowState) -> dict[str, Any]:
        if state.get("decision_planificador") == "rechazada":
            motivo = state.get("motivo_pendiente")
            motivo_rechazo = (
                f"Rechazada por el planificador: {motivo}"
                if isinstance(motivo, str) and motivo
                else "Rechazada por el planificador."
            )
        elif state.get("resultado_revision") == "invalida":
            revision = state.get("revision")
            errores = revision.get("errores") if isinstance(revision, dict) else None
            if not isinstance(errores, list) or any(not isinstance(error, str) for error in errores):
                raise ValueError("La revisión inválida requiere una lista de errores")
            motivo_rechazo = "Rechazada por revisión automática: " + "; ".join(errores)
        else:
            raise ValueError("rechazar_orden requiere rechazo del planificador o revisión inválida")

        datos_orden = state.get("orden_sistema")
        if isinstance(datos_orden, dict):
            rechazada = _orden_con_estado(
                OrdenSistema.model_validate(datos_orden),
                EstadoOrden.rechazada,
                motivo_rechazo,
                ahora_fn=ahora_fn,
            )
        else:
            rechazada = _orden_sistema_desde_borrador(
                state, EstadoOrden.rechazada, motivo_rechazo, ahora_fn=ahora_fn
            )
        emitida = _emitir_estado_orden(salida, rechazada, "rechazada", registrar_estado_orden)
        return {"orden_sistema": rechazada.model_dump(mode="json"), "orden_emitida": emitida}

    return guardar


def _nodo_marcar_ejecutada(
    salida: SalidaWorkflow | None,
    registrar_estado_orden: RegistrarEstadoOrden | None = None,
    ahora_fn: Callable[[], datetime] | None = None,
) -> Callable[[WorkflowState], dict[str, Any]]:
    def marcar(state: WorkflowState) -> dict[str, Any]:
        orden = OrdenSistema.model_validate(state.get("orden_sistema"))
        cierre = NotaCierre.model_validate(state.get("cierre"))
        if cierre.orden_id != orden.id:
            raise ValueError("El cierre no corresponde a la OrdenSistema aprobada")
        ejecutada = _orden_con_estado(orden, EstadoOrden.ejecutada, ahora_fn=ahora_fn)
        emitida = _emitir_estado_orden(salida, ejecutada, f"ejecutada:{cierre.id}", registrar_estado_orden)
        return {"orden_sistema": ejecutada.model_dump(mode="json"), "orden_emitida": emitida}

    return marcar


def _nodo_cerrar_orden(
    salida: SalidaWorkflow | None,
    registrar_estado_orden: RegistrarEstadoOrden | None = None,
    ahora_fn: Callable[[], datetime] | None = None,
) -> Callable[[WorkflowState], dict[str, Any]]:
    def cerrar(state: WorkflowState) -> dict[str, Any]:
        if state.get("decision_supervisor") != "cerrar":
            raise ValueError("cerrar_orden requiere decision_supervisor cerrar")
        orden = OrdenSistema.model_validate(state.get("orden_sistema"))
        cierre = NotaCierre.model_validate(state.get("cierre"))
        cerrada = _orden_con_estado(orden, EstadoOrden.cerrada, ahora_fn=ahora_fn)
        emitida = _emitir_estado_orden(salida, cerrada, f"cerrada:{cierre.id}", registrar_estado_orden)
        return {"orden_sistema": cerrada.model_dump(mode="json"), "orden_emitida": emitida}

    return cerrar


def _nodo_guardar_observada(
    salida: SalidaWorkflow | None,
    registrar_estado_orden: RegistrarEstadoOrden | None = None,
    ahora_fn: Callable[[], datetime] | None = None,
) -> Callable[[WorkflowState], dict[str, Any]]:
    def guardar(state: WorkflowState) -> dict[str, Any]:
        if state.get("decision_inspector") != "observar":
            raise ValueError("guardar_observada requiere decision_inspector observar")
        orden = OrdenSistema.model_validate(state.get("orden_sistema"))
        cierre = CierreValidado.model_validate(state.get("cierre_validado"))
        diferencias = [DiferenciaCierre.model_validate(item) for item in state.get("diferencias_cierre", [])]
        motivo = "; ".join(f"{item.tipo}: {item.codigo}" for item in diferencias)
        if not motivo:
            motivo = "Observación solicitada por el inspector."
        observada = _orden_con_estado(orden, EstadoOrden.observada, motivo, ahora_fn=ahora_fn)
        emitida = _emitir_estado_orden(salida, observada, f"observada:{cierre.id}", registrar_estado_orden)
        return {"orden_sistema": observada.model_dump(mode="json"), "orden_emitida": emitida}

    return guardar


def _fecha_inicio_orden(state: WorkflowState, orden: OrdenSistema) -> str | datetime:
    raw_evento = state.get("evento")
    if isinstance(raw_evento, Mapping) and isinstance(raw_evento.get("ts"), (str, datetime)):
        return raw_evento["ts"]  # type: ignore[return-value]
    return orden.ts


def _nodo_calcular_habilita(
    precios_contrato: Mapping[str, Decimal] | None = None,
    precios_por_lista: Mapping[str, Mapping[str, Decimal]] | None = None,
) -> Callable[[WorkflowState], dict[str, Any]]:
    def calcular(state: WorkflowState) -> dict[str, Any]:
        orden = OrdenSistema.model_validate(state.get("orden_sistema"))
        cierre = CierreValidado.model_validate(state.get("cierre_validado"))
        inventario = state.get("inventario")
        if not isinstance(inventario, dict):
            raise ValueError("calcular_habilita requiere inventario con costos de repuestos")
        fecha_inicio = _fecha_inicio_orden(state, orden)
        precios: Mapping[str, Decimal] | None
        if precios_por_lista is not None:
            lista = lista_contractual_para_fecha(fecha_inicio)
            precios = precios_por_lista[lista]
        else:
            precios = precios_contrato
        monto = calcular_monto_habilita(orden, cierre, precios, inventario, fecha_inicio=fecha_inicio)
        return {"monto_habilita_usd": float(monto)}

    return calcular


def _nodo_emitir_habilita(
    salida: SalidaWorkflow | None,
    asignar_numero_habilita: AsignarNumeroHabilita | None,
    registrar_estado_orden: RegistrarEstadoOrden | None = None,
    ahora_fn: Callable[[], datetime] | None = None,
) -> Callable[[WorkflowState], dict[str, Any]]:
    def emitir(state: WorkflowState) -> dict[str, Any]:
        orden = OrdenSistema.model_validate(state.get("orden_sistema"))
        monto = state.get("monto_habilita_usd")
        if isinstance(monto, bool) or not isinstance(monto, (float, int)) or monto < 0:
            raise ValueError("emitir_habilita requiere un monto no negativo")
        if asignar_numero_habilita is None:
            raise RuntimeError("emitir_habilita requiere numeración persistente por orden")
        ts_actual = ahora_fn() if ahora_fn is not None else datetime.now(UTC)
        numero = asignar_numero_habilita(orden.id, ts_actual.year)
        if not isinstance(numero, str) or re.fullmatch(r"HAB-\d{4}-\d{4}", numero) is None:
            raise ValueError("El asignador devolvió un número de Habilita inválido")
        datos = orden.model_dump(mode="python")
        datos.update(
            {
                "estado": EstadoOrden.certificada,
                "habilita": numero,
                "monto_habilita_usd": float(monto),
                "ts": ts_actual,
            }
        )
        certificada = OrdenSistema.model_validate(datos)
        _emitir_estado_orden(salida, certificada, "certificada", registrar_estado_orden)
        payload = certificada.model_dump(mode="json")
        return {
            "orden_sistema": payload,
            "numero_habilita": numero,
            "habilita": payload,
        }

    return emitir


def _ruta_revision(state: WorkflowState) -> str:
    resultado = state.get("resultado_revision")
    reintentos = state.get("reintentos_revision")
    if resultado == "valida":
        return "evaluar_aprobacion"
    if resultado == "invalida" and type(reintentos) is int:
        if reintentos <= MAX_REINTENTOS_REVISION:
            return "analizar_escalado"
        return "rechazar_orden"
    raise ValueError("revisar_orden requiere resultado_revision y reintentos_revision válidos")


def _ruta_aprobacion_reglas(state: WorkflowState) -> str:
    if state.get("orden_duplicada_de"):
        return "duplicada"
    aprobada = state.get("aprobada_por_reglas")
    if aprobada is True:
        return "guardar_aprobada"
    if aprobada is False:
        return "guardar_pendiente"
    raise ValueError("evaluar_aprobacion requiere aprobada_por_reglas")


def _ruta_decision_planificador(state: WorkflowState) -> str:
    decision = state.get("decision_planificador")
    if decision == "aprobada":
        return "guardar_aprobada"
    if decision == "rechazada":
        return "rechazar_orden"
    raise ValueError("esperar_decision requiere decision_planificador válida")


def _ruta_ejecutor(state: WorkflowState) -> str:
    ejecutor = state.get("ejecutor")
    if ejecutor == "propio":
        return "esperar_supervisor"
    if ejecutor == "contratista":
        return "esperar_inspector"
    raise ValueError("comparar_cierre requiere ejecutor válido en la orden aprobada")


def _ruta_decision_inspector(state: WorkflowState) -> str:
    decision = state.get("decision_inspector")
    if decision == "observar":
        return "guardar_observada"
    if decision == "certificar":
        return "calcular_habilita"
    raise ValueError("esperar_inspector requiere decision_inspector válida")


def construir_grafo(
    checkpointer: BaseCheckpointSaver | None = None,
    salida: SalidaWorkflow | None = None,
    cliente_asr: ClienteAsr | None = None,
    *,
    descargar_audio: DescargarAudio | None = None,
    cliente_vision: ClienteVision | None = None,
    descargar_imagen: DescargarImagen | None = None,
    asignar_numero_habilita: AsignarNumeroHabilita | None = None,
    buscar_orden_abierta: BuscarOrdenAbierta | None = None,
    registrar_estado_orden: RegistrarEstadoOrden | None = None,
    precios_contrato: Mapping[str, Decimal] | None = None,
    materiales: dict | None = None,
    recuperador: RecuperadorProtocol | None = None,
    analizador: AnalizadorEscalado | None = None,
    obtener_historial_ordenes: ObtenerHistorialOrdenes | None = None,
    router: RouterModelos | None = None,
    registro_decisiones: RegistroDecisiones | None = None,
    ahora_fn: Callable[[], datetime] | None = None,
) -> CompiledStateGraph[WorkflowState, None, WorkflowState, WorkflowState]:
    materiales = cargar_materiales() if materiales is None else materiales
    precios_por_lista = None if precios_contrato is not None else cargar_precios_por_lista()
    if recuperador is None:
        directorio_corpus = Path(__file__).resolve().parents[1] / "datos" / "documentos"
        recuperador_efectivo: RecuperadorProtocol = Recuperador(cargar_corpus(directorio_corpus))
    else:
        recuperador_efectivo = recuperador

    builder = StateGraph(WorkflowState)
    nodos: tuple[tuple[str, Callable[[WorkflowState], dict[str, Any]]], ...] = (
        ("analizar_fotos", _nodo_analizar_fotos(cliente_vision, descargar_imagen, router)),
        (
            "analizar_escalado",
            _nodo_analizar_escalado(
                recuperador_efectivo, analizador, obtener_historial_ordenes, router, materiales
            ),
        ),
        ("redactar_orden", _nodo_redactar_orden(materiales)),
        ("revisar_orden", _nodo_revisar_orden(materiales)),
        ("evaluar_aprobacion", _nodo_evaluar_aprobacion(buscar_orden_abierta, registro_decisiones)),
        ("guardar_pendiente", _nodo_guardar_pendiente(salida, registrar_estado_orden, ahora_fn)),
        ("rechazar_orden", _nodo_rechazar_orden(salida, registrar_estado_orden, ahora_fn)),
        ("guardar_aprobada", _nodo_guardar_aprobada(salida, registrar_estado_orden, ahora_fn)),
        ("marcar_ejecutada", _nodo_marcar_ejecutada(salida, registrar_estado_orden, ahora_fn)),
        ("interpretar_cierre", _nodo_interpretar_cierre(cliente_asr, descargar_audio)),
        ("comparar_cierre", _crear_nodo_comparar_cierre(registro_decisiones)),
        ("calcular_habilita", _nodo_calcular_habilita(precios_contrato, precios_por_lista)),
        (
            "emitir_habilita",
            _nodo_emitir_habilita(salida, asignar_numero_habilita, registrar_estado_orden, ahora_fn),
        ),
        ("cerrar_orden", _nodo_cerrar_orden(salida, registrar_estado_orden, ahora_fn)),
        ("guardar_observada", _nodo_guardar_observada(salida, registrar_estado_orden, ahora_fn)),
        ("esperar_decision", _nodo_esperar_decision),
        ("esperar_cierre", _nodo_esperar_cierre),
        ("esperar_nuevo_cierre", _nodo_esperar_cierre),
        ("esperar_supervisor", _nodo_esperar_supervisor),
        ("esperar_inspector", _nodo_esperar_inspector),
    )
    builder_dyn: Any = builder
    for nombre_nodo, fn_nodo in nodos:
        builder_dyn.add_node(nombre_nodo, fn_nodo)

    builder.add_edge(START, "analizar_fotos")
    builder.add_edge("analizar_fotos", "analizar_escalado")
    builder.add_edge("analizar_escalado", "redactar_orden")
    builder.add_edge("redactar_orden", "revisar_orden")
    builder.add_conditional_edges(
        "revisar_orden",
        _ruta_revision,
        {
            "evaluar_aprobacion": "evaluar_aprobacion",
            "analizar_escalado": "analizar_escalado",
            "rechazar_orden": "rechazar_orden",
        },
    )
    builder.add_edge("rechazar_orden", END)

    builder.add_conditional_edges(
        "evaluar_aprobacion",
        _ruta_aprobacion_reglas,
        {
            "guardar_aprobada": "guardar_aprobada",
            "guardar_pendiente": "guardar_pendiente",
            "duplicada": END,
        },
    )
    builder.add_edge("guardar_aprobada", "esperar_cierre")
    builder.add_edge("guardar_pendiente", "esperar_decision")
    builder.add_conditional_edges(
        "esperar_decision",
        _ruta_decision_planificador,
        {
            "guardar_aprobada": "guardar_aprobada",
            "rechazar_orden": "rechazar_orden",
        },
    )

    builder.add_edge("esperar_cierre", "marcar_ejecutada")
    builder.add_edge("esperar_nuevo_cierre", "marcar_ejecutada")
    builder.add_edge("marcar_ejecutada", "interpretar_cierre")
    builder.add_edge("interpretar_cierre", "comparar_cierre")
    builder.add_conditional_edges(
        "comparar_cierre",
        _ruta_ejecutor,
        {
            "esperar_supervisor": "esperar_supervisor",
            "esperar_inspector": "esperar_inspector",
        },
    )
    builder.add_edge("esperar_supervisor", "cerrar_orden")
    builder.add_edge("cerrar_orden", END)

    builder.add_conditional_edges(
        "esperar_inspector",
        _ruta_decision_inspector,
        {
            "guardar_observada": "guardar_observada",
            "calcular_habilita": "calcular_habilita",
        },
    )
    builder.add_edge("guardar_observada", "esperar_nuevo_cierre")
    builder.add_edge("calcular_habilita", "emitir_habilita")
    builder.add_edge("emitir_habilita", END)

    return builder.compile(checkpointer=checkpointer)


@contextmanager
def grafo_con_postgres(
    database_url: str,
    salida: SalidaWorkflow | None = None,
    cliente_asr: ClienteAsr | None = None,
    *,
    descargar_audio: DescargarAudio | None = None,
    cliente_vision: ClienteVision | None = None,
    descargar_imagen: DescargarImagen | None = None,
    asignar_numero_habilita: AsignarNumeroHabilita | None = None,
    buscar_orden_abierta: BuscarOrdenAbierta | None = None,
    registrar_estado_orden: RegistrarEstadoOrden | None = None,
    precios_contrato: Mapping[str, Decimal] | None = None,
    recuperador: RecuperadorProtocol | None = None,
    obtener_historial_ordenes: ObtenerHistorialOrdenes | None = None,
    router: RouterModelos | None = None,
    registro_decisiones: RegistroDecisiones | None = None,
    ahora_fn: Callable[[], datetime] | None = None,
) -> Generator[CompiledStateGraph[WorkflowState, None, WorkflowState, WorkflowState], None, None]:
    """Abre el saver, prepara sus tablas y mantiene vivo el grafo compilado."""
    with PostgresSaver.from_conn_string(database_url) as checkpointer:
        checkpointer.setup()
        yield construir_grafo(
            checkpointer,
            salida,
            cliente_asr,
            descargar_audio=descargar_audio,
            cliente_vision=cliente_vision,
            descargar_imagen=descargar_imagen,
            asignar_numero_habilita=asignar_numero_habilita,
            buscar_orden_abierta=buscar_orden_abierta,
            registrar_estado_orden=registrar_estado_orden,
            precios_contrato=precios_contrato,
            recuperador=recuperador,
            obtener_historial_ordenes=obtener_historial_ordenes,
            router=router,
            registro_decisiones=registro_decisiones,
            ahora_fn=ahora_fn,
        )
