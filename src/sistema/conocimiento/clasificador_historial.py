"""Clasificador determinista de fallas históricas sobre órdenes de mantenimiento."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence

CODIGOS_FALLA_VALIDOS: frozenset[str] = frozenset({f"F{i:02d}" for i in range(1, 11)})

_MARCADORES_F08 = (
    "mal trabado",
    "cartucho roto",
    "cartuchos partidos",
    "fuera del asiento",
    "bypass",
    "by-pass",
    "descalzado",
)

_TAREAS_A_FALLA: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("T-B-COR", ("COR-",), "F05"),
    ("T-B-EMP", ("TX-EMP-45",), "F01"),
    ("T-B-ROD", ("TX-ROD-CIG",), "F03"),
    ("T-B-ALI", ("ACO-ELAST-90",), "F06"),
    ("T-B-ACE", ("LUB-ISO-220", "TX-SELLO-CAR"), "F04"),
    ("T-I-CAL", (), "F10"),
    ("T-F-CAR", ("FC-",), "F07"),
)

_REGLAS_TEXTO: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("F09", ("piedras", "cavit", "npsh")),
    (
        "F10",
        ("transmisor", "deriva", "calibr", "linea de impulso", "congelada", "lectura fija", "cero corrido"),
    ),
    (
        "F06",
        (
            "desaline",
            "acople",
            "elastomero",
            "axial alta en 1x",
            "1x y 2x",
            "alineacion",
            "no golpea pero vibra",
        ),
    ),
    ("F03", ("bpfo", "bpfi", "ciguenal", "rodamiento", "pista externa", "pista interna", "cojinete")),
    ("F01", ("empaquetadura", "empaq", "prensa", "goteo por prensa", "perdida por sello")),
)

_FRASES_ACEITE = (
    "bajo",
    "reposicion",
    "completo nivel",
    "cmpleto nivel",
    "iso 220",
    "fuga",
    "nivel",
    "cambio",
)


def _normalizar(texto: object) -> str:
    s = unicodedata.normalize("NFD", str(texto or "").lower())
    return "".join(c for c in s if unicodedata.category(c) != "Mn")


def _contiene_alguno(texto: str, *frases: str) -> bool:
    return any(f in texto for f in frases)


def _extraer_contexto_orden(
    orden: Mapping[str, object],
) -> tuple[str, str, str, str, set[str], set[str]]:
    tareas_raw = orden.get("tareas") or []
    tareas = {str(t).strip().upper() for t in tareas_raw} if isinstance(tareas_raw, Sequence) else set()
    repuestos_raw = orden.get("repuestos") or []
    codigos_rep = (
        {
            str(r["codigo"]).strip().upper()
            for r in repuestos_raw
            if isinstance(r, Mapping) and r.get("codigo")
        }
        if isinstance(repuestos_raw, Sequence)
        else set()
    )
    equipo = str(orden.get("equipo") or "").strip().upper()
    tipo = _normalizar(orden.get("tipo"))
    trabajo = _normalizar(orden.get("trabajo_realizado"))
    campos = ("aviso", "sintoma", "trabajo_realizado", "observaciones", "notas", "descripcion")
    texto_completo = " ".join(p for p in (_normalizar(orden.get(c)) for c in campos) if p).strip()
    todo = f"{texto_completo} {' '.join(sorted(tareas)).lower()}".strip()
    return equipo, tipo, trabajo, todo, tareas, codigos_rep


def _es_rutina_sin_falla(equipo: str, tipo: str, todo: str, tareas: set[str], codigos_rep: set[str]) -> bool:
    if _contiene_alguno(todo, "medicion mensual", "vibraciones mensuales ok"):
        return True
    if tipo == "predictiva" and equipo == "PLANTA":
        if _contiene_alguno(todo, "sin novedad", "zona b", "valores globales", "todo ok"):
            return True
        if not codigos_rep and "I-VIB" in tareas and not _contiene_alguno(todo, "fuga", "alta", "golp"):
            return True
    if (
        "I-VAL" in tareas
        and not codigos_rep
        and _contiene_alguno(todo, "ok. se rearmo", "s/ novedad", "sin novedad", "se revisaron valvulas, ok")
    ):
        return True
    return _contiene_alguno(todo, "sin novedad") and not codigos_rep and "T-B-" not in " ".join(tareas)


def _clasificar_por_tarea_o_repuesto(
    es_filtro: bool,
    trabajo: str,
    todo: str,
    tareas: set[str],
    codigos_rep: set[str],
) -> str | None:
    if es_filtro and (
        _contiene_alguno(todo, *_MARCADORES_F08) or re.search(r"\b0[,.](?:0\d|1[0-4])\b", trabajo) is not None
    ):
        return "F08"
    for tarea, prefijos_rep, falla in _TAREAS_A_FALLA:
        if tarea in tareas or any(any(c.startswith(p) for p in prefijos_rep) for c in codigos_rep):
            return falla
    return None


def _clasificar_por_texto_sintomas(
    es_filtro: bool, todo: str, tareas: set[str], codigos_rep: set[str]
) -> str | None:
    for falla, frases in _REGLAS_TEXTO:
        if _contiene_alguno(todo, *frases):
            return falla
    if re.search(r"\breten(?:es)?\b", todo) is not None or (
        "aceite" in todo and _contiene_alguno(todo, *_FRASES_ACEITE)
    ):
        return "F04"
    if _contiene_alguno(todo, "correa", "polea", "chilla", "chirrido", "patina", "tensionado"):
        return "F05"
    if (
        "T-B-VAL" in tareas
        or "TX-VAL-KIT" in codigos_rep
        or _contiene_alguno(todo, "valvul", "pulsacion", "golpeteo", "golpea", "asiento")
    ):
        return "F02"
    if es_filtro and _contiene_alguno(todo, "dif", "delta p", "dp", "cartucho", "colmat", "tapado"):
        return "F07"
    return None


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

    equipo, tipo, trabajo, todo, tareas, codigos_rep = _extraer_contexto_orden(orden)
    if _es_rutina_sin_falla(equipo, tipo, todo, tareas, codigos_rep):
        return None

    es_filtro = equipo.startswith("F-") or _contiene_alguno(todo, "filtro", "cartucho")
    falla_tarea = _clasificar_por_tarea_o_repuesto(es_filtro, trabajo, todo, tareas, codigos_rep)
    if falla_tarea is not None:
        return falla_tarea
    return _clasificar_por_texto_sintomas(es_filtro, todo, tareas, codigos_rep)
