"""Extracción y comparación determinista de cierres de órdenes."""

from __future__ import annotations

import re
from collections import Counter
from typing import Literal

from planta_contrato import NotaCierre, OrdenSistema

from ..voz.numeros import numero_antes_de
from .analisis import _normalizar
from .modelos import CierreValidado, DiferenciaCierre, RepuestoCierre


def _cantidad_cierre_antes_de(texto: str, inicio: int) -> int | None:
    prefijo = texto[max(0, inicio - 100) : inicio]
    tramo = re.split(r"[,;]", prefijo)[-1]
    numero = numero_antes_de(tramo.split(), decimal=False)
    if numero is None or not numero.valor.is_integer() or numero.valor <= 0:
        return None
    return int(numero.valor)


def _extraer_tareas_cierre(texto: str, catalogo_tareas: dict[str, object]) -> set[str]:
    tareas_reportadas: set[str] = set()
    for clave in ("estandar", "no_estandar"):
        tareas = catalogo_tareas.get(clave)
        if not isinstance(tareas, list) or any(not isinstance(tarea, dict) for tarea in tareas):
            raise ValueError(f"catalogo_tareas['{clave}'] debe ser una lista de tareas")
        for tarea in tareas:
            codigo, nombre = tarea.get("codigo"), tarea.get("nombre")
            if not isinstance(codigo, str) or not isinstance(nombre, str):
                raise ValueError(f"Cada tarea de catalogo_tareas['{clave}'] requiere codigo y nombre")
            if _normalizar(nombre) in texto or _normalizar(codigo) in texto:
                tareas_reportadas.add(codigo)
    return tareas_reportadas


def _extraer_cierre(
    nota: NotaCierre,
    transcripcion: str,
    catalogo_tareas: dict[str, object],
    inventario: dict[str, object],
    advertencias: list[str],
) -> CierreValidado:
    texto = _normalizar(transcripcion)
    tareas_reportadas = _extraer_tareas_cierre(texto, catalogo_tareas)

    filas_repuestos = inventario.get("repuestos")
    if not isinstance(filas_repuestos, list) or any(not isinstance(fila, dict) for fila in filas_repuestos):
        raise ValueError("inventario debe contener la lista de repuestos")

    repuestos_reportados: dict[str, RepuestoCierre] = {}
    for fila in filas_repuestos:
        codigo, nombre = fila.get("codigo"), fila.get("nombre")
        if not isinstance(codigo, str) or not isinstance(nombre, str):
            raise ValueError("Cada repuesto del inventario requiere codigo y nombre")
        nombre_corto = nombre.split(" (", maxsplit=1)[0]
        inicio = texto.find(_normalizar(nombre_corto))
        if inicio < 0:
            inicio = texto.find(_normalizar(codigo))
        if inicio >= 0:
            repuestos_reportados[codigo] = RepuestoCierre(
                codigo=codigo,
                cantidad=_cantidad_cierre_antes_de(texto, inicio),
            )

    for match in re.finditer(r"\b([A-Z0-9]{2,4}(?:-[A-Z0-9]+){2,})\b", transcripcion, re.IGNORECASE):
        codigo = match.group(1).upper()
        prefijo = codigo.split("-", maxsplit=1)[0]
        if prefijo not in {"OT", "EV", "T", "I"} and codigo not in tareas_reportadas:
            if codigo not in repuestos_reportados:
                repuestos_reportados[codigo] = RepuestoCierre(
                    codigo=codigo,
                    cantidad=_cantidad_cierre_antes_de(texto, match.start()),
                )

    return CierreValidado(
        id=nota.id,
        orden_id=nota.orden_id,
        tecnico=nota.tecnico,
        empresa=nota.empresa,
        transcripcion=transcripcion,
        tareas_realizadas=sorted(tareas_reportadas),
        repuestos_usados=list(repuestos_reportados.values()),
        advertencias=advertencias,
    )


def _diferencias_tareas(orden: OrdenSistema, cierre: CierreValidado) -> list[DiferenciaCierre]:
    tareas_aprobadas = Counter(orden.tareas)
    tareas_reportadas = Counter(cierre.tareas_realizadas)
    diferencias: list[DiferenciaCierre] = []
    for codigo in sorted(tareas_aprobadas.keys() | tareas_reportadas.keys()):
        aprobada, reportada = tareas_aprobadas[codigo], tareas_reportadas[codigo]
        if aprobada > reportada:
            diferencias.append(
                DiferenciaCierre(
                    tipo="tarea_faltante",
                    codigo=codigo,
                    cantidad_aprobada=aprobada,
                    cantidad_reportada=reportada,
                )
            )
        elif reportada > aprobada:
            diferencias.append(
                DiferenciaCierre(
                    tipo="tarea_no_aprobada",
                    codigo=codigo,
                    cantidad_aprobada=aprobada,
                    cantidad_reportada=reportada,
                )
            )
    return diferencias


def _diferencias_cierre(orden: OrdenSistema, cierre: CierreValidado) -> list[DiferenciaCierre]:
    diferencias = _diferencias_tareas(orden, cierre)
    cantidades_aprobadas: Counter[str] = Counter()
    for repuesto in orden.repuestos:
        if not repuesto.cantidad.is_integer() or repuesto.cantidad <= 0:
            raise ValueError(f"Cantidad aprobada inválida para el repuesto {repuesto.codigo}")
        cantidades_aprobadas[repuesto.codigo] += int(repuesto.cantidad)

    cantidades_reportadas: Counter[str] = Counter()
    cantidades_desconocidas: set[str] = set()
    for repuesto in cierre.repuestos_usados:
        if repuesto.cantidad is None:
            cantidades_desconocidas.add(repuesto.codigo)
        else:
            cantidades_reportadas[repuesto.codigo] += repuesto.cantidad

    for codigo in sorted(
        cantidades_aprobadas.keys() | cantidades_reportadas.keys() | cantidades_desconocidas
    ):
        aprobada = cantidades_aprobadas[codigo]
        if codigo in cantidades_desconocidas:
            diferencias.append(
                DiferenciaCierre(tipo="cantidad_no_verificable", codigo=codigo, cantidad_aprobada=aprobada)
            )
            continue
        reportada = cantidades_reportadas[codigo]
        if aprobada != reportada:
            tipo: Literal["repuesto_faltante", "repuesto_no_aprobado"] = (
                "repuesto_faltante" if aprobada > reportada else "repuesto_no_aprobado"
            )
            diferencias.append(
                DiferenciaCierre(
                    tipo=tipo, codigo=codigo, cantidad_aprobada=aprobada, cantidad_reportada=reportada
                )
            )
    return diferencias
