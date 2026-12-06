"""Controles de seguridad defensiva contra inyección de instrucciones (Módulo 5.1)."""

from .inyeccion import (
    REPUESTOS_BLOQUEADOS_INYECCION,
    ResultadoInyeccion,
    detectar_inyeccion,
    envolver_datos_no_confiables,
    tareas_con_repuestos_bloqueados,
)

__all__ = [
    "REPUESTOS_BLOQUEADOS_INYECCION",
    "ResultadoInyeccion",
    "detectar_inyeccion",
    "envolver_datos_no_confiables",
    "tareas_con_repuestos_bloqueados",
]
