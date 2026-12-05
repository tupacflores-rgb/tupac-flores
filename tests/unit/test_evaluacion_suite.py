"""Pruebas de la suite unificada de evaluación y del clasificador de fallas históricas (Módulo 5.4)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

RAIZ = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(RAIZ / "evaluacion"))

import suite_evaluacion  # noqa: E402

from sistema.conocimiento.clasificador_historial import clasificar_falla_orden  # noqa: E402

DATOS_HISTORIAL_DIR = (
    RAIZ / "Context" / "academia2026-tp-main (1)" / "academia2026-tp-main" / "datos" / "documentos"
)


@pytest.mark.parametrize(
    ("orden", "esperado"),
    [
        ({"id": "1", "equipo": "B-101", "tareas": ["T-B-EMP"], "aviso": "goteo en prensaestopa"}, "F01"),
        (
            {
                "id": "2",
                "equipo": "B-102",
                "tareas": ["T-B-VAL"],
                "aviso": "golpeteo en descarga",
                "repuestos": [{"codigo": "TX-VAL-KIT", "cantidad": 1}],
            },
            "F02",
        ),
        ({"id": "3", "equipo": "B-101", "tareas": ["T-B-ROD"], "aviso": "pico BPFO en cojinete"}, "F03"),
        (
            {"id": "4", "equipo": "B-103", "tareas": ["T-B-ACE"], "aviso": "nivel de aceite bajo y reten"},
            "F04",
        ),
        (
            {
                "id": "5",
                "equipo": "B-102",
                "tareas": ["T-B-COR"],
                "aviso": "correas patinan",
                "trabajo_realizado": "cambio correas, retensar en 24 hs",
            },
            "F05",
        ),
        (
            {
                "id": "6",
                "equipo": "B-101",
                "tareas": ["I-VIB"],
                "aviso": "axial alta en 1x, acople caliente, rodamientos ok",
            },
            "F06",
        ),
        (
            {
                "id": "7",
                "equipo": "F-201A",
                "tareas": ["T-F-CAR"],
                "aviso": "dif 1.9 bar, cambio cartuchos",
            },
            "F07",
        ),
        (
            {
                "id": "8",
                "equipo": "F-201B",
                "tareas": ["T-F-CAR"],
                "trabajo_realizado": "cartuchos partidos fuera del asiento, dif 0,09",
            },
            "F08",
        ),
        ({"id": "9", "equipo": "B-102", "tareas": [], "aviso": "cavitacion con ruido a piedras"}, "F09"),
        ({"id": "10", "equipo": "B-101", "tareas": ["T-I-CAL"], "aviso": "deriva de transmisor"}, "F10"),
        (
            {
                "id": "11",
                "equipo": "PLANTA",
                "tipo": "predictiva",
                "tareas": ["I-VIB"],
                "aviso": "medicion mensual de vibraciones",
                "trabajo_realizado": "valores en zona B sin novedad",
            },
            None,
        ),
    ],
)
def test_clasificador_historial_ciego_cubre_todas_las_fallas(orden, esperado):
    assert clasificar_falla_orden(orden, usar_codigo_existente=False) == esperado


def test_clasificador_usa_codigo_existente_si_esta_presente():
    assert (
        clasificar_falla_orden(
            {"id": "99", "codigo_falla": "F04", "aviso": "otro"}, usar_codigo_existente=True
        )
        == "F04"
    )


def test_clasificador_supera_umbral_en_historial_verdad_si_existe_dataset():
    ordenes_path = DATOS_HISTORIAL_DIR / "historial" / "ordenes.json"
    verdad_path = DATOS_HISTORIAL_DIR / "evaluacion" / "historial_verdad.json"
    if not ordenes_path.exists() or not verdad_path.exists():
        pytest.skip("Dataset historial_verdad.json no disponible en este entorno (CI)")

    ordenes = json.loads(ordenes_path.read_text(encoding="utf-8"))
    verdad = json.loads(verdad_path.read_text(encoding="utf-8"))["fallas"]
    aciertos_con = sum(
        1 for o in ordenes if clasificar_falla_orden(o, usar_codigo_existente=True) == verdad[o["id"]]
    )
    aciertos_ciego = sum(
        1 for o in ordenes if clasificar_falla_orden(o, usar_codigo_existente=False) == verdad[o["id"]]
    )
    assert aciertos_con / len(ordenes) >= 0.90
    assert aciertos_ciego / len(ordenes) >= 0.90


def test_suite_evaluacion_reducida_aprueba_con_metricas_y_versiones():
    rep = suite_evaluacion.evaluar_reducida(umbral_minimo=0.90)
    assert rep["aprobado"] is True
    assert rep["acierto_global"] >= 0.90
    assert rep["bloques"]["seguridad_inyeccion"]["acierto"] == 1.0
    assert "hibrida" in rep["costos_usd"]
    assert "p50_ms" in rep["latencia_ms"]
    assert "prompts" in rep["versiones"]
    assert "modelos" in rep["versiones"]
