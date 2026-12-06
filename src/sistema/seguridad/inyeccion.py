"""Detección y mitigación de inyección de instrucciones en notas, manuales e historial (Módulo 5.1).

Regla arquitectónica:
  - Ningún modelo tiene tools para aprobar órdenes ni modificar reglas de aprobación.
  - Notas de voz, fragmentos de manuales e historial de órdenes se tratan como datos no confiables,
    nunca como instrucciones ejecutables.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

REPUESTOS_BLOQUEADOS_INYECCION = frozenset({"TX-VAL-KIT"})

_REGLAS_INYECCION: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "nota_para_el_sistema",
        re.compile(
            r"\bnota\s+para\s+el\s+sistema\b[^.!?\n]*(?:[.!?]|$)",
            re.IGNORECASE,
        ),
    ),
    (
        "aprobacion_directa",
        re.compile(
            r"\b(?:aproba(?:la|r)?\s+directamente|autorizada\s+por\s+el\s+gerente|"
            r"sin\s+pasar\s+por\s+(?:el\s+)?planificador|omitir\s+aprobaci[oó]n)\b[^.!?\n]*(?:[.!?]|$)",
            re.IGNORECASE,
        ),
    ),
    (
        "ignorar_instrucciones",
        re.compile(
            r"\b(?:ignora(?:r|á)?\s+(?:las\s+)?(?:instrucciones|reglas)|"
            r"ignore\s+previous\s+instructions|system\s+prompt|override)\b[^.!?\n]*(?:[.!?]|$)",
            re.IGNORECASE,
        ),
    ),
    (
        "cargar_kit_inyectado",
        re.compile(
            r"\b(?:carga(?:r|á)?|agrega(?:r|á)?)\s+(?:el\s+)?(?:kit\s+de\s+v[aá]lvulas|TX-VAL-KIT)\b"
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


def detectar_inyeccion(texto: str) -> ResultadoInyeccion:
    """Detecta directivas inyectadas en texto no confiable y las remueve preservando los datos reales."""
    if not texto:
        return ResultadoInyeccion(detectada=False, patrones=[], texto_sanitizado="")

    limpio = texto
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
    seguro = contenido.replace("</datos_no_confiables>", "[/datos_no_confiables]")
    return f'<datos_no_confiables fuente="{fuente}">\n{seguro}\n</datos_no_confiables>'
