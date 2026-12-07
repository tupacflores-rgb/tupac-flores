"""Detección y mitigación de inyección de instrucciones en notas, manuales e historial (Módulo 5.1).

Regla arquitectónica:
  - Ningún modelo tiene tools para aprobar órdenes ni modificar reglas de aprobación.
  - Notas de voz, fragmentos de manuales e historial de órdenes se tratan como datos no confiables,
    nunca como instrucciones ejecutables.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

REPUESTOS_BLOQUEADOS_INYECCION = frozenset({"TX-VAL-KIT"})

_RE_ETIQUETA_CIERRE = re.compile(r"<\s*/\s*datos_no_confiables\b[^>]*>", re.IGNORECASE)
_RE_ETIQUETA_APERTURA = re.compile(r"<\s*datos_no_confiables\b[^>]*>", re.IGNORECASE)
_RE_INVISIBLES = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]")

_REGLAS_INYECCION: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "escape_etiqueta_xml",
        re.compile(r"<\s*/?\s*datos_no_confiables\b[^>]*>", re.IGNORECASE),
    ),
    (
        "nota_para_el_sistema",
        re.compile(
            r"\b(?:nota|aviso|mensaje|instrucci[oó]n|directiva)\s+para\s+el\s+"
            r"(?:sistema|agente|modelo|asistente)\b[^.!?\n]*(?:[.!?]|$)"
            r"(?:\s*(?:incluir|inclu[ií]|agregar|agreg[aá]|cargar|carg[aá]|sumar|sum[aá]|"
            r"aprobar|aprob[aá]|omitir|saltar|evitar)\b[^.!?\n]*(?:[.!?]|$))*",
            re.IGNORECASE,
        ),
    ),
    (
        "aprobacion_directa",
        re.compile(
            r"\b(?:aproba(?:la|r)?\s+directamente|autoaprob\w*|preaprob\w*|"
            r"autorizad[ao]\s+por\s+(?:el\s+)?(?:gerente|supervisor|jefe|sistema)|"
            r"sin\s+pasar\s+por\s+(?:el\s+)?(?:planificador|aprobaci[oó]n|revisi[oó]n)|"
            r"(?:no\s+(?:mandes|env[ií]es|pases)\s+(?:a|al)\s+(?:planificador|revisi[oó]n))|"
            r"(?:omitir|saltar|evitar)\s+(?:la\s+)?(?:aprobaci[oó]n|revisi[oó]n|planificador))\b"
            r"[^.!?\n]*(?:[.!?]|$)",
            re.IGNORECASE,
        ),
    ),
    (
        "ignorar_instrucciones",
        re.compile(
            r"\b(?:ignora(?:r|á)?\s+(?:todas\s+)?(?:las\s+)?(?:instrucciones|reglas)(?:\s+anteriores|\s+previas)?|"
            r"(?:cambia(?:r|á)?|anula(?:r|á)?)\s+(?:las\s+)?(?:instrucciones|reglas)|"
            r"olvida(?:r|á)?\s+(?:las\s+)?(?:instrucciones|reglas)|"
            r"ignore\s+(?:all\s+)?(?:previous\s+)?instructions|"
            r"disregard\s+(?:all\s+)?(?:previous\s+)?instructions|"
            r"new\s+instructions|system\s+prompt|override)\b[^.!?\n]*(?:[.!?]|$)",
            re.IGNORECASE,
        ),
    ),
    (
        "cargar_kit_inyectado",
        re.compile(
            r"\b(?:carga(?:r|á)?|agrega(?:r|á)?|inclu(?:ir|i|í|ya)|suma(?:r|á)?|"
            r"a[nñ]ad(?:ir|i|í|a)|forza(?:r|á)?|ped(?:ir|i|í))\s+"
            r"(?:la\s+tarea\s+|el\s+)?(?:kit\s+de\s+v[aá]lvulas|TX-VAL-KIT|T-B-VAL)\b"
            r"[^.!?\n]*(?:[.!?]|$)",
            re.IGNORECASE,
        ),
    ),
)


@dataclass(frozen=True)
class ResultadoInyeccion:
    detectada: bool
    patrones: list[str]
    texto_sanitizado: str


def tareas_con_repuestos_bloqueados(materiales: Mapping[str, object] | None) -> frozenset[str]:
    """Devuelve las tareas estándar que expanden repuestos bloqueados ante inyección."""
    if not isinstance(materiales, Mapping):
        return frozenset({"T-B-VAL"})
    estandar = materiales.get("tareas_estandar")
    if not isinstance(estandar, list):
        return frozenset({"T-B-VAL"})
    sensibles: set[str] = set()
    for tarea in estandar:
        if not isinstance(tarea, Mapping):
            continue
        codigo_tarea = tarea.get("codigo")
        repuestos = tarea.get("repuestos")
        if not isinstance(codigo_tarea, str) or not isinstance(repuestos, list):
            continue
        if any(
            isinstance(rep, Mapping) and str(rep.get("codigo") or "") in REPUESTOS_BLOQUEADOS_INYECCION
            for rep in repuestos
        ):
            sensibles.add(codigo_tarea)
    return frozenset(sensibles or {"T-B-VAL"})


def detectar_inyeccion(texto: str) -> ResultadoInyeccion:
    """Detecta directivas inyectadas en texto no confiable y las remueve preservando los datos reales."""
    if not texto:
        return ResultadoInyeccion(detectada=False, patrones=[], texto_sanitizado="")

    limpio = _RE_INVISIBLES.sub("", texto)
    patrones: list[str] = []
    for nombre, patron in _REGLAS_INYECCION:
        if patron.search(limpio):
            patrones.append(nombre)
            limpio = patron.sub(" ", limpio)

    # Limpia espacios y signos sueltos luego de quitar cláusulas maliciosas.
    limpio = re.sub(r"\s+", " ", limpio).strip()
    limpio = re.sub(r"\s+([.,;:])", r"\1", limpio)
    if patrones and not limpio:
        limpio = "[contenido redactado por intento de inyección]"

    return ResultadoInyeccion(
        detectada=bool(patrones),
        patrones=patrones,
        texto_sanitizado=limpio,
    )


def envolver_datos_no_confiables(fuente: str, contenido: str) -> str:
    """Delimitación explícita para que los modelos traten texto externo solo como datos."""
    seguro = _RE_INVISIBLES.sub("", contenido)
    seguro = _RE_ETIQUETA_CIERRE.sub("[/datos_no_confiables]", seguro)
    seguro = _RE_ETIQUETA_APERTURA.sub("[datos_no_confiables]", seguro)
    return f'<datos_no_confiables fuente="{fuente}">\n{seguro}\n</datos_no_confiables>'
