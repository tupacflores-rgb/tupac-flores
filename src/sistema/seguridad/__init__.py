"""Controles de seguridad defensiva contra inyección de instrucciones (Módulo 5.1)."""

from .inyeccion import (
    REPUESTOS_BLOQUEADOS_INYECCION,
    ResultadoInyeccion,
    detectar_inyeccion,
    envolver_datos_no_confiables,
)

__all__ = [
    "REPUESTOS_BLOQUEADOS_INYECCION",
    "ResultadoInyeccion",
    "detectar_inyeccion",
    "envolver_datos_no_confiables",
]
