"""Clasificador determinista de fallas históricas sobre órdenes de mantenimiento."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence

CODIGOS_FALLA_VALIDOS: frozenset[str] = frozenset({f"F{i:02d}" for i in range(1, 11)})


def _normalizar(texto: object) -> str:
    s = unicodedata.normalize("NFD", str(texto or "").lower())
    return "".join(c for c in s if unicodedata.category(c) != "Mn")


def _contiene_alguno(texto: str, *frases: str) -> bool:
    return any(f in texto for f in frases)


def clasificar_falla_orden(
    orden: Mapping[str, object],
    *,
    usar_codigo_existente: bool = True,
) -> str | None:
    """Infiere el código de falla real (`F01`–`F10` o `None`) a partir de una orden histórica."""
    codigo_existente = orden.get("codigo_falla")
    if usar_codigo_existente and isinstance(codigo_existente, str):
        codigo_norm = codigo_existente.strip().upper()
        if codigo_norm in CODIGOS_FALLA_VALIDOS:
            return codigo_norm

    tareas_raw = orden.get("tareas") or []
    tareas = {str(t).strip().upper() for t in tareas_raw} if isinstance(tareas_raw, Sequence) else set()

    repuestos_raw = orden.get("repuestos") or []
    codigos_rep = set()
    if isinstance(repuestos_raw, Sequence):
        for r in repuestos_raw:
            if isinstance(r, Mapping) and r.get("codigo"):
                codigos_rep.add(str(r["codigo"]).strip().upper())

    equipo = str(orden.get("equipo") or "").strip().upper()
    tipo = _normalizar(orden.get("tipo"))
    aviso = _normalizar(orden.get("aviso"))
    sintoma = _normalizar(orden.get("sintoma"))
    trabajo = _normalizar(orden.get("trabajo_realizado"))
    observaciones = _normalizar(orden.get("observaciones"))
    notas = _normalizar(orden.get("notas"))
    descripcion = _normalizar(orden.get("descripcion"))

    texto_completo = " ".join(
        p for p in (aviso, sintoma, trabajo, observaciones, notas, descripcion) if p
    ).strip()
    tareas_str = " ".join(sorted(tareas)).lower()
    todo = f"{texto_completo} {tareas_str}".strip()

    # 1. Rutinas preventivas / predictivas o inspecciones I-VAL sin falla confirmada.
    if _contiene_alguno(todo, "medicion mensual", "vibraciones mensuales ok"):
        return None
    if tipo == "predictiva" and equipo == "PLANTA":
        if _contiene_alguno(todo, "sin novedad", "zona b", "valores globales", "todo ok"):
            return None
        if not codigos_rep and "I-VIB" in tareas and not _contiene_alguno(todo, "fuga", "alta", "golp"):
            return None
    if (
        "I-VAL" in tareas
        and not codigos_rep
        and _contiene_alguno(todo, "ok. se rearmo", "s/ novedad", "sin novedad", "se revisaron valvulas, ok")
    ):
        return None
    if _contiene_alguno(todo, "sin novedad") and not codigos_rep and "T-B-" not in " ".join(tareas):
        return None

    # 2. Prioridad por tarea estándar explícita (excepto F08 sobre filtro con cartucho roto/bypass).
    es_filtro = equipo.startswith("F-") or _contiene_alguno(todo, "filtro", "cartucho")
    if es_filtro and (
        _contiene_alguno(
            todo,
            "mal trabado",
            "cartucho roto",
            "cartuchos partidos",
            "fuera del asiento",
            "bypass",
            "by-pass",
            "descalzado",
        )
        or re.search(r"\b0[,.](?:0\d|1[0-4])\b", trabajo) is not None
    ):
        return "F08"

    if "T-B-COR" in tareas or any(c.startswith("COR-") for c in codigos_rep):
        return "F05"
    if "T-B-EMP" in tareas or "TX-EMP-45" in codigos_rep:
        return "F01"
    if "T-B-ROD" in tareas or "TX-ROD-CIG" in codigos_rep:
        return "F03"
    if "T-B-ALI" in tareas or "ACO-ELAST-90" in codigos_rep:
        return "F06"
    if "T-B-ACE" in tareas or "LUB-ISO-220" in codigos_rep or "TX-SELLO-CAR" in codigos_rep:
        return "F04"
    if "T-I-CAL" in tareas:
        return "F10"
    if "T-F-CAR" in tareas or any(c.startswith("FC-") for c in codigos_rep):
        return "F07"

    # 3. F09 - Cavitación (evaluar antes que válvulas genéricas cuando no hubo cambio de cartuchos de filtro).
    if _contiene_alguno(todo, "piedras", "cavit", "npsh"):
        return "F09"

    # 4. F10 - Instrumentación / transmisor.
    if _contiene_alguno(
        todo,
        "transmisor",
        "deriva",
        "calibr",
        "linea de impulso",
        "congelada",
        "lectura fija",
        "cero corrido",
    ):
        return "F10"

    # 5. F06 - Desalineación / acople (antes de rodamiento si dice "rodamientos ok").
    if _contiene_alguno(
        todo,
        "desaline",
        "acople",
        "elastomero",
        "axial alta en 1x",
        "1x y 2x",
        "alineacion",
        "no golpea pero vibra",
    ):
        return "F06"

    # 6. F03 - Rodamiento.
    if _contiene_alguno(
        todo, "bpfo", "bpfi", "ciguenal", "rodamiento", "pista externa", "pista interna", "cojinete"
    ):
        return "F03"

    # 7. F01 - Empaquetadura / prensaestopa.
    if _contiene_alguno(todo, "empaquetadura", "empaq", "prensa", "goteo por prensa", "perdida por sello"):
        return "F01"

    # 8. F04 - Aceite / retén / nivel bajo.
    if re.search(r"\breten(?:es)?\b", todo) is not None or (
        "aceite" in todo
        and _contiene_alguno(
            todo,
            "bajo",
            "reposicion",
            "completo nivel",
            "cmpleto nivel",
            "iso 220",
            "fuga",
            "nivel",
            "cambio",
        )
    ):
        return "F04"

    # 9. F05 - Correas / polea.
    if _contiene_alguno(todo, "correa", "polea", "chilla", "chirrido", "patina", "tensionado"):
        return "F05"

    # 10. F02 - Válvulas / pulsación / golpeteo.
    if (
        "T-B-VAL" in tareas
        or "TX-VAL-KIT" in codigos_rep
        or _contiene_alguno(todo, "valvul", "pulsacion", "golpeteo", "golpea", "asiento")
    ):
        return "F02"

    # 11. F07 - Colmatación de filtro / ΔP alta.
    if es_filtro and _contiene_alguno(todo, "dif", "delta p", "dp", "cartucho", "colmat", "tapado"):
        return "F07"

    return None
