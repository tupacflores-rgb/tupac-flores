"""Interfaz CLI para publicar decisiones humanas (HITL) por MQTT."""

from __future__ import annotations

import argparse
import os
import secrets
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import paho.mqtt.publish as mqtt_publish
from pydantic import ValidationError

from sistema.workflow.decisiones import (
    Decision,
    DecisionInspector,
    DecisionPlanificador,
    DecisionSupervisor,
    firmar_decision,
)
from sistema.workflow.topicos import (
    TOPICO_DECISION_INSPECTOR,
    TOPICO_DECISION_PLANIFICADOR,
    TOPICO_DECISION_SUPERVISOR,
)

_CONTRATOS_POR_ROL: dict[str, tuple[str, type[Decision]]] = {
    "planificador": (TOPICO_DECISION_PLANIFICADOR, DecisionPlanificador),
    "supervisor": (TOPICO_DECISION_SUPERVISOR, DecisionSupervisor),
    "inspector": (TOPICO_DECISION_INSPECTOR, DecisionInspector),
}

_OPCIONES_POR_ROL: dict[str, tuple[str, ...]] = {
    "planificador": ("aprobada", "rechazada"),
    "supervisor": ("cerrar",),
    "inspector": ("certificar", "observar"),
}


def construir_mensaje_decision(
    rol: str,
    orden_id: str,
    decision: str,
    *,
    aprobador: str | None = None,
    hmac_secret: str = "",
) -> tuple[str, str]:
    """Valida una decisión humana con Pydantic y devuelve ``(topico, json_payload)``."""
    contrato = _CONTRATOS_POR_ROL.get(rol)
    if contrato is None:
        raise ValueError(f"Rol desconocido: {rol!r}. Roles válidos: {', '.join(_CONTRATOS_POR_ROL)}")
    topico, modelo_cls = contrato
    ts: str | None = None
    nonce: str | None = None
    firma: str | None = None
    if hmac_secret:
        if not aprobador:
            raise ValueError("Con HITL_HMAC_SECRET activo es obligatorio indicar --aprobador")
        ts = datetime.now(UTC).isoformat()
        nonce = secrets.token_hex(12)
        firma = firmar_decision(orden_id, decision, aprobador, hmac_secret, rol=rol, ts=ts, nonce=nonce)
    modelo = modelo_cls(
        orden_id=orden_id,
        decision=decision,
        aprobador=aprobador,
        ts=ts,
        nonce=nonce,
        firma=firma,
    )
    return topico, modelo.model_dump_json(exclude_none=True)


def publicar_decision(
    rol: str,
    orden_id: str,
    decision: str,
    *,
    mqtt_host: str = "localhost",
    mqtt_port: int = 1883,
    mqtt_user: str = "",
    mqtt_password: str = "",
    mqtt_tls: bool = False,
    mqtt_ca_certs: str = "",
    aprobador: str | None = None,
    hmac_secret: str = "",
    dry_run: bool = False,
    publicador: Callable[..., None] | None = None,
) -> tuple[str, str]:
    """Construye y publica una decisión humana por MQTT (o la imprime si ``dry_run=True``)."""
    topico, payload = construir_mensaje_decision(
        rol, orden_id, decision, aprobador=aprobador, hmac_secret=hmac_secret
    )
    if dry_run:
        print(f"[dry-run] {topico} {payload}")
        return topico, payload

    enviar = publicador if publicador is not None else mqtt_publish.single
    kwargs: dict[str, Any] = {"payload": payload, "hostname": mqtt_host, "port": mqtt_port, "qos": 1}
    if mqtt_user:
        kwargs["auth"] = {"username": mqtt_user, "password": mqtt_password or None}
    if mqtt_tls:
        kwargs["tls"] = {"ca_certs": mqtt_ca_certs or None}
    enviar(topico, **kwargs)
    return topico, payload


def _construir_parser() -> argparse.ArgumentParser:
    comunes = argparse.ArgumentParser(add_help=False)
    comunes.add_argument("--mqtt-host", default=argparse.SUPPRESS)
    comunes.add_argument("--mqtt-port", type=int, default=argparse.SUPPRESS)
    comunes.add_argument("--mqtt-user", default=argparse.SUPPRESS)
    comunes.add_argument("--mqtt-password", default=argparse.SUPPRESS)
    comunes.add_argument("--mqtt-tls", action="store_true", default=argparse.SUPPRESS)
    comunes.add_argument("--mqtt-ca-certs", default=argparse.SUPPRESS)
    comunes.add_argument("--aprobador", default=argparse.SUPPRESS)
    comunes.add_argument("--hmac-secret", default=argparse.SUPPRESS)
    comunes.add_argument("--dry-run", action="store_true", default=argparse.SUPPRESS)

    parser = argparse.ArgumentParser(
        prog="python -m sistema.workflow.cli",
        description="Publica decisiones humanas HITL del workflow por MQTT.",
        parents=[comunes],
    )
    subparsers = parser.add_subparsers(dest="rol", required=True, metavar="ROL")

    for rol, opciones in _OPCIONES_POR_ROL.items():
        sub = subparsers.add_parser(rol, parents=[comunes], help=f"Publica una decisión de {rol}.")
        sub.add_argument("orden_id", help="Identificador de la orden de trabajo.")
        sub.add_argument("--decision", required=True, choices=opciones)

    return parser


def main(argv: list[str] | None = None) -> int:
    """Entrypoint de la CLI de decisiones HITL."""
    parser = _construir_parser()
    args = parser.parse_args(argv)

    mqtt_host = getattr(args, "mqtt_host", os.environ.get("MQTT_HOST", "localhost"))
    puerto_env = os.environ.get("MQTT_PUERTO") or os.environ.get("MQTT_PORT") or "1883"
    mqtt_port = getattr(args, "mqtt_port", int(puerto_env))
    mqtt_user = getattr(args, "mqtt_user", os.environ.get("MQTT_USUARIO", ""))
    mqtt_password = getattr(args, "mqtt_password", os.environ.get("MQTT_PASSWORD", ""))
    mqtt_tls_env = os.environ.get("MQTT_TLS", "").strip().lower() in {"1", "true", "si", "sí", "yes"}
    mqtt_tls = getattr(args, "mqtt_tls", mqtt_tls_env)
    mqtt_ca_certs = getattr(args, "mqtt_ca_certs", os.environ.get("MQTT_CA_CERTS", ""))
    aprobador = getattr(args, "aprobador", os.environ.get("HITL_APROBADOR") or None)
    hmac_secret = getattr(args, "hmac_secret", os.environ.get("HITL_HMAC_SECRET", ""))
    dry_run = getattr(args, "dry_run", False)

    try:
        publicar_decision(
            args.rol,
            args.orden_id,
            args.decision,
            mqtt_host=mqtt_host,
            mqtt_port=mqtt_port,
            mqtt_user=mqtt_user,
            mqtt_password=mqtt_password,
            mqtt_tls=mqtt_tls,
            mqtt_ca_certs=mqtt_ca_certs,
            aprobador=aprobador,
            hmac_secret=hmac_secret,
            dry_run=dry_run,
        )
    except (ValidationError, ValueError) as exc:
        print(f"Error de validación: {exc}", file=sys.stderr)
        return 2

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
