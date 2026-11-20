"""Grafo del ciclo de vida de órdenes de mantenimiento.

Los nodos son stubs; las funciones de enrutamiento ya definen las transiciones
esperadas y requieren que el estado contenga sus decisiones explícitamente.
"""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Literal, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph


class WorkflowState(TypedDict, total=False):
    evento: dict[str, object]
    correlation_id: str
    fotos: list[dict[str, object]]
    hallazgos_visuales: list[dict[str, object]]
    evidencia_rag: list[dict[str, object]]
    analisis: dict[str, object]
    orden: dict[str, object]
    resultado_revision: Literal["valida", "invalida"]
    reintentos_revision: int
    aprobada_por_reglas: bool
    decision_planificador: Literal["aprobada", "rechazada"]
    ejecutor: Literal["propio", "contratista"]
    cierre: dict[str, object]
    diferencias_cierre: list[dict[str, object]]
    decision_inspector: Literal["observar", "certificar"]
    habilita: dict[str, object]


MAX_REINTENTOS_REVISION = 2


def _stub(nombre: str) -> Callable[[WorkflowState], dict[str, object]]:
    def nodo(_: WorkflowState) -> dict[str, object]:
        print(nombre)
        return {}

    return nodo


def _ruta_revision(state: WorkflowState) -> str:
    resultado = state.get("resultado_revision")
    reintentos = state.get("reintentos_revision")
    if resultado == "valida":
        return "evaluar_aprobacion"
    if resultado == "invalida" and isinstance(reintentos, int):
        if reintentos <= MAX_REINTENTOS_REVISION:
            return "redactar_orden"
        return "rechazar_orden"
    raise ValueError("revisar_orden requiere resultado_revision y reintentos_revision válidos")


def _ruta_aprobacion_reglas(state: WorkflowState) -> str:
    aprobada = state.get("aprobada_por_reglas")
    if aprobada is True:
        return "guardar_aprobada"
    if aprobada is False:
        return "guardar_pendiente"
    raise ValueError("evaluar_aprobacion requiere aprobada_por_reglas")


def _ruta_decision_planificador(state: WorkflowState) -> str:
    decision = state.get("decision_planificador")
    if decision == "aprobada":
        return "publicar_orden"
    if decision == "rechazada":
        return "guardar_rechazo"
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
) -> CompiledStateGraph[WorkflowState, None, WorkflowState, WorkflowState]:
    builder = StateGraph(WorkflowState)

    nodos = (
        "analizar_fotos",
        "analizar_escalado",
        "redactar_orden",
        "revisar_orden",
        "evaluar_aprobacion",
        "rechazar_orden",
        "guardar_aprobada",
        "guardar_pendiente",
        "esperar_decision",
        "guardar_rechazo",
        "publicar_orden",
        "esperar_cierre",
        "esperar_nuevo_cierre",
        "interpretar_cierre",
        "comparar_cierre",
        "esperar_supervisor",
        "cerrar_orden",
        "esperar_inspector",
        "guardar_observada",
        "calcular_habilita",
        "emitir_habilita",
    )
    for nombre in nodos:
        builder.add_node(nombre, _stub(nombre))

    builder.add_edge(START, "analizar_fotos")
    builder.add_edge("analizar_fotos", "analizar_escalado")
    builder.add_edge("analizar_escalado", "redactar_orden")
    builder.add_edge("redactar_orden", "revisar_orden")
    builder.add_conditional_edges(
        "revisar_orden",
        _ruta_revision,
        {
            "evaluar_aprobacion": "evaluar_aprobacion",
            "redactar_orden": "redactar_orden",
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
        },
    )
    builder.add_edge("guardar_aprobada", "publicar_orden")
    builder.add_edge("guardar_pendiente", "esperar_decision")
    builder.add_conditional_edges(
        "esperar_decision",
        _ruta_decision_planificador,
        {
            "publicar_orden": "publicar_orden",
            "guardar_rechazo": "guardar_rechazo",
        },
    )
    builder.add_edge("guardar_rechazo", END)

    builder.add_edge("publicar_orden", "esperar_cierre")
    builder.add_edge("esperar_cierre", "interpretar_cierre")
    builder.add_edge("esperar_nuevo_cierre", "interpretar_cierre")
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
) -> Generator[CompiledStateGraph[WorkflowState, None, WorkflowState, WorkflowState], None, None]:
    """Abre el saver, prepara sus tablas y mantiene vivo el grafo compilado."""
    with PostgresSaver.from_conn_string(database_url) as checkpointer:
        checkpointer.setup()
        yield construir_grafo(checkpointer)
