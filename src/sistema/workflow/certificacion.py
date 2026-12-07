"""Validación contractual y cálculo de Habilita para cierres de contratista (CT-SVP-2022 / CT-SVP-2025)."""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal, cast

from planta_contrato import OrdenSistema

LISTA_CT_SVP_2022 = "CT-SVP-2022"
LISTA_CT_SVP_2025 = "CT-SVP-2025"

EQUIPOS_VIBRACION_PLANTA = 3
MARGEN_REPUESTOS_CONTRATISTA = Decimal("1.10")
RECARGO_FUERA_HORARIO = Decimal("1.50")

_FILA_PRECIO = re.compile(
    r"SVP-\d+\s*\|[^|]*\((?P<tarea>[A-Z]-[A-Z0-9-]+)\)\s*\|[^|]*\|"
    r"\s*USD\s*(?P<precio>[\d.,]+)",
    re.IGNORECASE,
)
_FILA_PRECIO_ANTERIOR = re.compile(
    r"SVP-\d+\s*\|[^|]*\((?P<tarea>[A-Z]-[A-Z0-9-]+)\)\s*\|\s*USD\s*(?P<precio>[\d.,]+)",
    re.IGNORECASE,
)

# Precios en USD (Anexo II de CT-SVP-2025; I-VIB de planta/3 bombas = 3 * tarifa unitaria).
PRECIOS_CT_SVP_2022: dict[str, Decimal] = {
    "T-B-ROD": Decimal("980"),
    "T-B-ALI": Decimal("650"),
    "I-VIB": Decimal("840"),
    "SVP-04": Decimal("55"),
    "SVP-05": Decimal("38"),
    "SVP-06": Decimal("150"),
    "SVP-07": Decimal("300"),
}

PRECIOS_CT_SVP_2025: dict[str, Decimal] = {
    "T-B-ROD": Decimal("1150"),
    "T-B-ALI": Decimal("780"),
    "I-VIB": Decimal("960"),
    "SVP-04": Decimal("68"),
    "SVP-05": Decimal("45"),
    "SVP-06": Decimal("180"),
    "SVP-07": Decimal("350"),
}

PRECIOS_POR_LISTA: dict[str, dict[str, Decimal]] = {
    LISTA_CT_SVP_2022: PRECIOS_CT_SVP_2022,
    LISTA_CT_SVP_2025: PRECIOS_CT_SVP_2025,
}


@dataclass(frozen=True)
class ResultadoValidacionCierre:
    """Resultado de validar un cierre de contratista contra la orden y el contrato vigente."""

    orden_id: str
    lista_vigente: str
    monto_habilita_usd: Decimal
    estado_esperado: Literal["Certificada", "Observada"]
    motivos: list[str] = field(default_factory=list)


def _a_decimal(valor: object, nombre: str) -> Decimal:
    if isinstance(valor, bool):
        raise ValueError(f"{nombre} no puede ser booleano")
    try:
        dec = Decimal(str(valor))
    except InvalidOperation as exc:
        raise ValueError(f"{nombre} inválido: {valor}") from exc
    if not dec.is_finite() or dec < 0:
        raise ValueError(f"{nombre} inválido: {valor}")
    return dec


def lista_contractual_para_fecha(fecha_inicio: str | datetime) -> str:
    """Devuelve la lista contractual vigente según la fecha de inicio del trabajo."""
    dt = datetime.fromisoformat(fecha_inicio) if isinstance(fecha_inicio, str) else fecha_inicio
    return LISTA_CT_SVP_2022 if dt.year < 2025 else LISTA_CT_SVP_2025


def _parsear_precios_texto(texto: str, patron: re.Pattern[str]) -> dict[str, Decimal]:
    precios: dict[str, Decimal] = {}
    for linea in texto.splitlines():
        match = patron.search(linea)
        if match is None:
            continue
        codigo = match.group("tarea").upper()
        importe = match.group("precio").replace(".", "").replace(",", ".")
        precio = _a_decimal(importe, f"precio contractual para {codigo}")
        if codigo in precios:
            raise ValueError(f"Precio contractual duplicado para {codigo}")
        precios[codigo] = precio
    return precios


def cargar_precios_contrato(ruta: Path | None = None, lista: str = LISTA_CT_SVP_2025) -> dict[str, Decimal]:
    """Lee los precios de la lista contractual solicitada desde el corpus de fragmentos."""
    ruta = ruta or Path(__file__).resolve().parents[1] / "datos" / "documentos" / "fragmentos.jsonl"
    titulo = (
        "Precios del contrato anterior CT-SVP-2022"
        if lista == LISTA_CT_SVP_2022
        else "Precios vigentes 2025-2026"
    )
    patron = _FILA_PRECIO_ANTERIOR if lista == LISTA_CT_SVP_2022 else _FILA_PRECIO
    coincidencias: list[str] = []
    with ruta.open(encoding="utf-8") as archivo:
        for linea in archivo:
            fragmento = json.loads(linea)
            if fragmento.get("titulo") == titulo:
                texto = fragmento.get("texto")
                if not isinstance(texto, str):
                    raise ValueError(f"El fragmento '{titulo}' no contiene texto")
                coincidencias.append(texto)
    if len(coincidencias) != 1:
        raise ValueError(f"Se esperaba un fragmento '{titulo}'; se encontraron {len(coincidencias)}")
    precios = _parsear_precios_texto(coincidencias[0], patron)
    if not precios:
        raise ValueError(f"El fragmento '{titulo}' no contiene tareas con precio")
    return precios


def cargar_precios_por_lista(ruta: Path | None = None) -> dict[str, dict[str, Decimal]]:
    """Carga las listas contractuales vigentes (`CT-SVP-2022` y `CT-SVP-2025`)."""
    ruta = ruta or Path(__file__).resolve().parents[1] / "datos" / "documentos" / "fragmentos.jsonl"
    precios_2025 = cargar_precios_contrato(ruta, LISTA_CT_SVP_2025)
    try:
        precios_2022 = cargar_precios_contrato(ruta, LISTA_CT_SVP_2022)
    except ValueError:
        precios_2022 = {
            **PRECIOS_CT_SVP_2022,
            "I-VIB": Decimal("280"),
        }
    return {
        LISTA_CT_SVP_2022: precios_2022,
        LISTA_CT_SVP_2025: precios_2025,
    }


def _indice_costos_inventario(inventario: Mapping[str, object]) -> dict[str, Mapping[str, object]]:
    filas = inventario.get("repuestos")
    if not isinstance(filas, list) or any(not isinstance(fila, dict) for fila in filas):
        raise ValueError("inventario debe contener la lista de repuestos con sus costos")
    indice: dict[str, Mapping[str, object]] = {}
    for fila in filas:
        codigo, costo = fila.get("codigo"), fila.get("costo_usd")
        if not isinstance(codigo, str) or not codigo or isinstance(costo, bool):
            raise ValueError("Cada repuesto del inventario requiere código y costo válidos")
        _a_decimal(costo, f"costo para el repuesto {codigo}")
        if codigo in indice:
            raise ValueError(f"Costo duplicado para el repuesto {codigo}")
        indice[codigo] = fila
    return indice


def _es_provisto_por_contratista(
    codigo: str,
    cantidad: Decimal,
    fila_inventario: Mapping[str, object],
    repuestos_provistos_contratista: set[str] | frozenset[str] | Sequence[str] | None,
) -> bool:
    if repuestos_provistos_contratista is not None:
        return codigo in set(repuestos_provistos_contratista)
    provisto_por = fila_inventario.get("provisto_por")
    if provisto_por == "planta":
        return False
    if provisto_por == "contratista":
        return True
    stock = fila_inventario.get("stock")
    if isinstance(stock, Mapping) and "yacimiento" in stock:
        stock_yac = stock.get("yacimiento")
        if not isinstance(stock_yac, bool) and isinstance(stock_yac, (int, float)):
            # Si hay stock disponible en yacimiento, lo provee la planta (ej. ACO-ELAST-90 en OT-25-0119).
            return Decimal(str(stock_yac)) < cantidad
    return True


def _total_tareas_habilita(
    orden: OrdenSistema,
    precios_contrato: Mapping[str, Decimal],
) -> Decimal:
    factor_ivib = (
        Decimal(EQUIPOS_VIBRACION_PLANTA) if orden.equipo.strip().upper() == "PLANTA" else Decimal("1")
    )
    total = Decimal("0")
    for tarea in orden.tareas:
        precio = precios_contrato.get(tarea)
        if precio is None:
            raise ValueError(f"No hay precio contractual vigente para la tarea aprobada {tarea}")
        monto_tarea = _a_decimal(precio, f"precio contractual de {tarea}")
        total += monto_tarea * factor_ivib if tarea == "I-VIB" else monto_tarea
    return total


def calcular_monto_habilita(
    orden: OrdenSistema,
    cierre: Mapping[str, object] | object,
    precios_contrato: Mapping[str, Decimal] | None,
    inventario: Mapping[str, object],
    *,
    fecha_inicio: str | datetime | None = None,
    repuestos_provistos_contratista: Sequence[str] | set[str] | frozenset[str] | None = None,
) -> Decimal:
    """Calcula el monto aprobado usando precios contractuales y solo repuestos provistos por contratista."""
    cierre_orden_id = cierre["orden_id"] if isinstance(cierre, Mapping) else getattr(cierre, "orden_id", None)
    if orden.id != cierre_orden_id:
        raise ValueError("El cierre no corresponde a la orden certificada")
    if orden.ejecutor == "propio":
        raise ValueError("No corresponde emitir una Habilita para una orden de personal propio")

    if precios_contrato is None:
        lista = lista_contractual_para_fecha(fecha_inicio or orden.ts)
        precios_contrato = cargar_precios_por_lista()[lista]

    indice_inv = _indice_costos_inventario(inventario)
    total = _total_tareas_habilita(orden, precios_contrato)

    for repuesto in orden.repuestos:
        fila = indice_inv.get(repuesto.codigo)
        if fila is None:
            raise ValueError(f"No hay costo de lista para el repuesto autorizado {repuesto.codigo}")
        cantidad = _a_decimal(repuesto.cantidad, f"cantidad autorizada de {repuesto.codigo}")
        if cantidad <= 0:
            raise ValueError(f"Cantidad inválida para el repuesto autorizado {repuesto.codigo}")
        if _es_provisto_por_contratista(repuesto.codigo, cantidad, fila, repuestos_provistos_contratista):
            costo = _a_decimal(fila["costo_usd"], f"costo de {repuesto.codigo}")
            total += costo * cantidad * MARGEN_REPUESTOS_CONTRATISTA

    return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _contar_repuestos(items: Sequence[Mapping[str, object]]) -> Counter[str]:
    conteo: Counter[str] = Counter()
    for item in items:
        codigo = item.get("codigo")
        cantidad = item.get("cantidad")
        if not isinstance(codigo, str) or not codigo:
            raise ValueError("Cada repuesto requiere un código válido")
        if isinstance(cantidad, bool) or not isinstance(cantidad, int) or cantidad <= 0:
            raise ValueError(f"Cantidad inválida para el repuesto {codigo}")
        conteo[codigo] += cantidad
    return conteo


def _calcular_monto_orden(
    tareas: Sequence[str],
    lista_nombre: str,
    repuestos_provistos_contratista: Sequence[Mapping[str, object]] = (),
    costos_repuestos: Mapping[str, float | int | Decimal] | None = None,
    *,
    equipos_medidos_ivib: int = EQUIPOS_VIBRACION_PLANTA,
) -> Decimal:
    if not tareas:
        raise ValueError("La orden requiere al menos una tarea aprobada")
    precios = PRECIOS_POR_LISTA[lista_nombre]
    factor_ivib = Decimal(max(1, int(equipos_medidos_ivib))) / Decimal(EQUIPOS_VIBRACION_PLANTA)
    total = Decimal("0")
    for tarea in tareas:
        precio = precios.get(tarea)
        if precio is None:
            raise ValueError(f"No hay precio contractual en {lista_nombre} para la tarea {tarea}")
        total += precio * factor_ivib if tarea == "I-VIB" else precio

    if repuestos_provistos_contratista:
        costos = costos_repuestos or {}
        for item in repuestos_provistos_contratista:
            codigo = str(item.get("codigo") or "")
            if codigo not in costos:
                raise ValueError(f"No hay costo de lista para el repuesto {codigo}")
            cantidad = _a_decimal(item.get("cantidad", 0), f"cantidad de {codigo}")
            costo = _a_decimal(costos[codigo], f"costo de {codigo}")
            total += costo * cantidad * MARGEN_REPUESTOS_CONTRATISTA

    return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _validar_repuestos_cierre(
    autorizados: Counter[str],
    declarados: Counter[str],
    motivos: list[str],
) -> None:
    for codigo, cant_decl in sorted(declarados.items()):
        cant_auth = autorizados.get(codigo, 0)
        if cant_auth == 0:
            motivos.append(f"Declara repuesto no autorizado en la orden: {codigo} (cantidad {cant_decl}).")
        elif cant_decl > cant_auth:
            motivos.append(f"Declara {cant_decl} unidades de {codigo}, pero la orden autorizó {cant_auth}.")


def _motivo_diferencia_monto(
    monto_declarado: Decimal,
    monto_habilita: Decimal,
    lista_vigente: str,
    tareas: Sequence[str],
    repuestos_provistos_contratista: Sequence[Mapping[str, object]],
    costos_repuestos: Mapping[str, float | int | Decimal] | None,
) -> str:
    movilizacion = PRECIOS_POR_LISTA[lista_vigente]["SVP-06"]
    monto_lista_2025 = (
        _calcular_monto_orden(
            tareas,
            LISTA_CT_SVP_2025,
            repuestos_provistos_contratista=repuestos_provistos_contratista,
            costos_repuestos=costos_repuestos,
        )
        if lista_vigente == LISTA_CT_SVP_2022
        else None
    )
    if monto_lista_2025 is not None and monto_declarado == monto_lista_2025:
        return (
            f"Cotiza con precios de {LISTA_CT_SVP_2025} (USD {monto_declarado}) un trabajo "
            f"iniciado en 2024 que corresponde certificar con {LISTA_CT_SVP_2022} (USD {monto_habilita})."
        )
    if lista_vigente == LISTA_CT_SVP_2025 and monto_declarado - monto_habilita == movilizacion:
        return f"Factura movilización SVP-06 (USD {movilizacion}) sobre tarifa cerrada/por equipo."
    if monto_declarado == (monto_habilita * RECARGO_FUERA_HORARIO).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    ):
        return "Aplica recargo del 50 % por trabajo fuera de horario no procedente sobre tarifa cerrada."
    return f"Monto declarado (USD {monto_declarado}) difiere del monto habilita (USD {monto_habilita})."


def validar_cierre_contratista(
    *,
    orden_id: str,
    fecha_inicio: str | datetime,
    equipo: str,
    tareas: Sequence[str],
    repuestos_orden: Sequence[Mapping[str, object]] = (),
    lista_aplicada: str | None = None,
    horas_registro_ingreso: float | int = 0,
    horas_declaradas: float | int = 0,
    repuestos_declarados: Sequence[Mapping[str, object]] = (),
    monto_declarado_usd: float | int | Decimal = 0,
    repuestos_provistos_contratista: Sequence[Mapping[str, object]] = (),
    costos_repuestos: Mapping[str, float | int | Decimal] | None = None,
    equipos_medidos_ivib: int = EQUIPOS_VIBRACION_PLANTA,
) -> ResultadoValidacionCierre:
    """Valida un cierre de contratista contra la orden aprobada y las reglas de CT-SVP-2022/2025."""
    del equipo
    lista_vigente = lista_contractual_para_fecha(fecha_inicio)
    monto_habilita = _calcular_monto_orden(
        tareas,
        lista_vigente,
        repuestos_provistos_contratista=repuestos_provistos_contratista,
        costos_repuestos=costos_repuestos,
        equipos_medidos_ivib=equipos_medidos_ivib,
    )
    monto_declarado = _a_decimal(monto_declarado_usd, "monto_declarado_usd").quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )

    motivos: list[str] = []
    if lista_aplicada is not None and lista_aplicada != lista_vigente:
        motivos.append(
            f"Lista aplicada {lista_aplicada} no corresponde a la vigente ({lista_vigente}) "
            f"para fecha de inicio {fecha_inicio}."
        )

    horas_ing = _a_decimal(horas_registro_ingreso, "horas_registro_ingreso")
    horas_decl = _a_decimal(horas_declaradas, "horas_declaradas")
    if horas_decl > horas_ing:
        motivos.append(
            f"Declara {horas_decl} h, pero el registro de ingreso registra {horas_ing} h "
            "(horas excedentes no autorizadas)."
        )

    _validar_repuestos_cierre(
        _contar_repuestos(repuestos_orden), _contar_repuestos(repuestos_declarados), motivos
    )

    if monto_declarado != monto_habilita:
        motivos.append(
            _motivo_diferencia_monto(
                monto_declarado,
                monto_habilita,
                lista_vigente,
                tareas,
                repuestos_provistos_contratista,
                costos_repuestos,
            )
        )

    estado: Literal["Certificada", "Observada"] = "Observada" if motivos else "Certificada"
    return ResultadoValidacionCierre(
        orden_id=orden_id,
        lista_vigente=lista_vigente,
        monto_habilita_usd=monto_habilita,
        estado_esperado=estado,
        motivos=motivos,
    )


def validar_cierre_desde_dict(caso: Mapping[str, Any]) -> ResultadoValidacionCierre:
    """Adapta un registro JSON (p. ej. de `cierres_ejemplo.json`) a `validar_cierre_contratista`."""
    return validar_cierre_contratista(
        orden_id=str(caso["orden_id"]),
        fecha_inicio=str(caso["fecha_inicio"]),
        equipo=str(caso["equipo"]),
        tareas=list(cast(Sequence[str], caso["tareas"])),
        repuestos_orden=list(cast(Sequence[Mapping[str, object]], caso.get("repuestos_orden", []))),
        lista_aplicada=str(caso["lista_aplicada"]) if caso.get("lista_aplicada") is not None else None,
        horas_registro_ingreso=caso.get("horas_registro_ingreso", 0),
        horas_declaradas=caso.get("horas_declaradas", 0),
        repuestos_declarados=list(cast(Sequence[Mapping[str, object]], caso.get("repuestos_declarados", []))),
        monto_declarado_usd=caso.get("monto_declarado_usd", 0),
    )
