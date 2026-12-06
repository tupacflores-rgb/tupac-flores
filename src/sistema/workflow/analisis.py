"""Clasificación determinista de síntomas, enriquecimiento con historial y detección visual."""

from __future__ import annotations

import logging
import unicodedata
from collections.abc import Mapping

from pydantic import BaseModel

from ..conocimiento.clasificador_historial import clasificar_falla_orden
from .modelos import AnalisisEscalado, CausaEscalado, ObtenerHistorialOrdenes, WorkflowState

log = logging.getLogger("sistema.workflow")

TAREA_NO_ESTANDAR = "NO-ESTANDAR"

_REGLAS_BOMBA: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("T-B-EMP", ("empaquetadura", "goteo", "fuga", "reten")),
    ("T-B-VAL", ("f02", "valv", "golpete", "pulsac", "martilleo")),
    (
        "T-B-ROD",
        (
            "f03",
            "ruido raro de rodamiento",
            "ruido de rodamiento",
            "rodamiento caliente",
            "temperatura alta del rodamiento",
            "ciguenal",
            "cojinete",
        ),
    ),
    ("T-B-COR", ("f05", "correa", "chirrido")),
    ("T-B-ALI", ("f06", "acople", "elastomero", "desaline")),
    (
        "T-B-ACE",
        ("f04", "nivel de aceite", "aceite bajo", "visor de aceite", "sin aceite", "temperatura_aceite"),
    ),
)

_MARCADORES_DANO_ESTRUCTURAL = (
    "rotura_descarga",
    "dano_estructural",
    "dano estructural",
    "rotura con salida",
)


def _normalizar(texto: str) -> str:
    descompuesto = unicodedata.normalize("NFD", texto.casefold())
    return "".join(c for c in descompuesto if unicodedata.category(c) != "Mn")


def _evento_dict(evento: object) -> dict[str, object]:
    if isinstance(evento, BaseModel):
        return evento.model_dump(mode="python")
    if isinstance(evento, dict):
        return evento
    raise ValueError("El estado requiere un Evento Escalado")


def _clasificar_por_texto(fragmento: str, equipo: str) -> list[str] | None:
    if equipo.startswith("B-"):
        for tarea, palabras in _REGLAS_BOMBA:
            if any(palabra in fragmento for palabra in palabras):
                return [tarea]
        return None
    if equipo.startswith("F-") and (
        any(p in fragmento for p in ("filtro", "cartucho", "colmatac", "f07", "f08", "diferencial alto"))
        or (
            "presion_diferencial" in fragmento
            and any(p in fragmento for p in ("fuera de limites", "alto", "baja"))
        )
    ):
        return ["T-F-CAR"]
    return None


def _tareas_basicas(texto: str, equipo: str) -> list[str]:
    texto_norm = _normalizar(texto)
    porcion_anomalia = texto_norm.split("parte del equipo:", 1)[0].strip()
    if porcion_anomalia and porcion_anomalia != texto_norm:
        coincidencia = _clasificar_por_texto(porcion_anomalia, equipo)
        if coincidencia is not None:
            return coincidencia
    coincidencia = _clasificar_por_texto(texto_norm, equipo)
    if coincidencia is not None:
        return coincidencia
    if equipo.startswith("B-"):
        return ["I-VIB"]
    return [TAREA_NO_ESTANDAR]


def _obtener_historial_seguro(
    obtener_historial_ordenes: ObtenerHistorialOrdenes | None,
    equipo: str,
) -> list[dict[str, object]]:
    if obtener_historial_ordenes is None:
        return []
    try:
        bruto = obtener_historial_ordenes(equipo)
    except Exception as exc:
        log.warning("no se pudo consultar historial de órdenes para %s: %s", equipo, exc)
        return []
    if not isinstance(bruto, list) or any(not isinstance(item, dict) for item in bruto):
        log.warning("historial de órdenes inválido para %s: se esperaba lista de objetos", equipo)
        return []
    return bruto


def _evidencia_orden_historial(orden: Mapping[str, object]) -> tuple[str, dict[str, object]]:
    orden_id = str(orden.get("id") or orden.get("orden_id") or "sin-id")
    cita = f"historial {orden_id}"
    texto = " | ".join(
        parte
        for parte in (
            str(orden.get("equipo") or ""),
            str(orden.get("aviso") or ""),
            str(orden.get("trabajo_realizado") or ""),
        )
        if parte
    )
    return cita, {
        "cita": cita,
        "titulo": f"Historial {orden_id}",
        "texto": texto[:1200],
        "puntaje": 1.0,
    }


def _agregar_causa_historial(
    causas: list[CausaEscalado],
    citas: list[str],
    evidencia_actualizada: list[dict[str, object]],
    citas_presentes: set[object],
    descripcion: str,
    orden_ref: Mapping[str, object],
) -> None:
    cita, item_evidencia = _evidencia_orden_historial(orden_ref)
    if cita not in citas_presentes:
        evidencia_actualizada.append(item_evidencia)
        citas_presentes.add(cita)
    if cita not in citas:
        citas.append(cita)
    causas.insert(
        0,
        CausaEscalado(descripcion=descripcion, cita=cita, evidencia=str(item_evidencia["texto"])),
    )


def _enriquecer_con_historial(
    analisis: AnalisisEscalado,
    evidencia: list[dict[str, object]],
    texto_contexto: str,
    equipo: str,
    historial: list[dict[str, object]],
) -> tuple[AnalisisEscalado, list[dict[str, object]]]:
    if not historial or not equipo.startswith("B-"):
        return analisis, evidencia

    sintoma_norm = _normalizar(texto_contexto).split("tendencia (", 1)[0]
    causas = list(analisis.causas)
    tareas_sugeridas = list(analisis.tareas_sugeridas)
    citas = list(analisis.citas)
    evidencia_actualizada = list(evidencia)
    citas_presentes = {item.get("cita") for item in evidencia_actualizada}

    por_falla: dict[str, list[Mapping[str, object]]] = {}
    for orden in historial:
        falla = clasificar_falla_orden(orden)
        if falla is not None:
            por_falla.setdefault(falla, []).append(orden)

    reglas_historial: tuple[tuple[bool, list[Mapping[str, object]], str], ...] = (
        (
            "vibrac" in sintoma_norm and tareas_sugeridas == ["I-VIB"],
            por_falla.get("F02", []),
            "Posible desalineación o daño en acople (vibración repetida tras cambio de válvulas)",
        ),
        (
            any(p in sintoma_norm for p in ("empaquetadura", "goteo", "fuga", "reten")),
            por_falla.get("F01", []),
            "Posible émbolo rayado por cambio repetido de empaquetadura",
        ),
        (
            tareas_sugeridas == ["T-B-VAL"] or "valv" in sintoma_norm,
            por_falla.get("F02", []),
            "Posible cartucho roto en filtro primario (desgaste repetido de válvulas)",
        ),
        (
            any(p in sintoma_norm for p in ("f09", "piedras adentro", "cavit")),
            por_falla.get("F09", []),
            "Posible filtro primario colmatado (cavitación recurrente)",
        ),
        (
            "aceite" in sintoma_norm or "f04" in sintoma_norm or tareas_sugeridas == ["T-B-ACE"],
            por_falla.get("F04", []),
            "Posible fuga por retén del piñón (reposiciones repetidas de aceite)",
        ),
    )

    for aplica, ordenes_rel, desc in reglas_historial:
        if aplica and ordenes_rel:
            _agregar_causa_historial(
                causas, citas, evidencia_actualizada, citas_presentes, desc, ordenes_rel[0]
            )

    return (
        AnalisisEscalado(
            causas=causas,
            tareas_sugeridas=tareas_sugeridas,
            citas=citas,
            repuestos_sugeridos=list(analisis.repuestos_sugeridos),
        ),
        evidencia_actualizada,
    )


def _analisis_basico(
    evidencia_rag: list[dict[str, object]], texto_contexto: str, equipo: str
) -> AnalisisEscalado:
    causas = [
        CausaEscalado(
            descripcion=str(evidencia["titulo"]),
            cita=str(evidencia["cita"]),
            evidencia=str(evidencia["texto"]),
        )
        for evidencia in evidencia_rag[:3]
    ]
    return AnalisisEscalado(
        causas=causas,
        tareas_sugeridas=_tareas_basicas(texto_contexto, equipo),
        citas=list(dict.fromkeys(str(evidencia["cita"]) for evidencia in evidencia_rag)),
    )


def _hallazgo_indica_dano_grave(hallazgo: object) -> bool:
    if isinstance(hallazgo, BaseModel):
        hallazgo = hallazgo.model_dump(mode="python")
    if not isinstance(hallazgo, dict):
        return False
    severidad = _normalizar(str(hallazgo.get("severidad") or "")).strip()
    if severidad in {"grave", "critica", "critico", "estructural"}:
        return True
    detalle = _normalizar(f"{hallazgo.get('objeto') or ''} {hallazgo.get('descripcion') or ''}")
    return "dano estructural" in detalle or "rotura" in detalle


def _hay_dano_estructural_grave(state: WorkflowState) -> bool:
    """Detecta daño estructural grave desde hallazgos visuales o metadatos deterministas."""
    hallazgos = state.get("hallazgos_visuales", [])
    if isinstance(hallazgos, list) and any(_hallazgo_indica_dano_grave(h) for h in hallazgos):
        return True

    textos: list[str] = []
    for foto in state.get("fotos", []) if isinstance(state.get("fotos"), list) else []:
        url = foto.get("url") if isinstance(foto, dict) else (foto if isinstance(foto, str) else None)
        if isinstance(url, str) and url:
            textos.append(_normalizar(url))

    evento = state.get("evento")
    if isinstance(evento, BaseModel):
        evento = evento.model_dump(mode="python")
    if isinstance(evento, dict):
        resumen = evento.get("resumen")
        if isinstance(resumen, str) and resumen:
            textos.append(_normalizar(resumen))

    return any(marcador in texto for texto in textos for marcador in _MARCADORES_DANO_ESTRUCTURAL)
