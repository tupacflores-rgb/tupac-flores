"""Modelos de estado, contratos y protocolos compartidos del workflow de órdenes."""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal, Protocol, TypedDict

from pydantic import BaseModel, ConfigDict, Field

from .reglas import RepuestoOrden


class WorkflowState(TypedDict, total=False):
    evento: dict[str, object]
    correlation_id: str
    fotos: list[dict[str, object]]
    hallazgos_visuales: list[dict[str, object]]
    evidencia_rag: list[dict[str, object]]
    historial_ordenes: list[dict[str, object]]
    analisis: dict[str, object]
    inyeccion_detectada: list[str]
    origen_analisis: str
    orden: dict[str, object]
    revision: dict[str, object]
    resultado_revision: Literal["valida", "invalida"]
    reintentos_revision: int
    errores_revision_previa: list[str]
    catalogo_tareas: dict[str, object]
    inventario: dict[str, object]
    reserva_disponible: bool
    evaluacion_aprobacion: dict[str, object]
    aprobada_por_reglas: bool
    motivo_pendiente: str
    decision_planificador: Literal["aprobada", "rechazada"]
    aprobador_planificador: str
    decision_supervisor: Literal["cerrar"]
    aprobador_supervisor: str
    ejecutor: Literal["propio", "contratista"]
    cierre: dict[str, object]
    cierre_validado: dict[str, object]
    diferencias_cierre: list[dict[str, object]]
    decision_inspector: Literal["observar", "certificar"]
    aprobador_inspector: str
    orden_sistema: dict[str, object]
    orden_emitida: bool
    orden_duplicada_de: str
    monto_habilita_usd: float
    numero_habilita: str
    habilita: dict[str, object]


class CausaEscalado(BaseModel):
    model_config = ConfigDict(extra="forbid")

    descripcion: str
    cita: str
    evidencia: str


class AnalisisEscalado(BaseModel):
    model_config = ConfigDict(extra="forbid")

    causas: list[CausaEscalado] = Field(default_factory=list)
    tareas_sugeridas: list[str] = Field(min_length=1)
    citas: list[str] = Field(default_factory=list)
    repuestos_sugeridos: list[RepuestoOrden] = Field(default_factory=list)


class ResultadoRevision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    valida: bool
    errores: list[str] = Field(default_factory=list)
    citas_validas: list[str] = Field(default_factory=list)
    repuestos_validos: list[str] = Field(default_factory=list)


class RepuestoCierre(BaseModel):
    model_config = ConfigDict(extra="forbid")

    codigo: str
    cantidad: int | None = Field(default=None, gt=0)


class CierreValidado(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    orden_id: str
    tecnico: str
    empresa: str
    transcripcion: str
    tareas_realizadas: list[str] = Field(default_factory=list)
    repuestos_usados: list[RepuestoCierre] = Field(default_factory=list)
    advertencias: list[str] = Field(default_factory=list)


class DiferenciaCierre(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tipo: Literal[
        "tarea_faltante",
        "tarea_no_aprobada",
        "repuesto_faltante",
        "repuesto_no_aprobado",
        "cantidad_no_verificable",
    ]
    codigo: str
    cantidad_aprobada: int | None = None
    cantidad_reportada: int | None = None


class RecuperadorProtocol(Protocol):
    def buscar(
        self,
        pregunta: str,
        k: int = 5,
        *,
        incluir_vencidos: bool = False,
        equipo: str | None = None,
        documento: str | None = None,
    ) -> list: ...


class SalidaWorkflow(Protocol):
    def emitir(self, id_: str, topico: str, modelo: BaseModel) -> bool: ...


AnalizadorEscalado = Callable[
    [dict[str, object], list[dict[str, object]]], AnalisisEscalado | dict[str, object]
]
DescargarAudio = Callable[[str], bytes]
DescargarImagen = Callable[[str], bytes]
AsignarNumeroHabilita = Callable[[str, int], str]
BuscarOrdenAbierta = Callable[[str, list[str], str | None], str | None]
RegistrarEstadoOrden = Callable[[str, str, list[str], str], None]
ObtenerHistorialOrdenes = Callable[[str], list[dict[str, object]]]
