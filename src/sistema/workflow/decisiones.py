"""Contratos MQTT y autenticación HMAC-SHA256 para las decisiones humanas del workflow."""

from __future__ import annotations

import hashlib
import hmac
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    orden_id: str = Field(min_length=1)
    decision: str
    aprobador: str | None = Field(default=None, min_length=1)
    firma: str | None = Field(default=None, min_length=16)


class DecisionPlanificador(Decision):
    decision: Literal["aprobada", "rechazada"]


class DecisionSupervisor(Decision):
    decision: Literal["cerrar"]


class DecisionInspector(Decision):
    decision: Literal["certificar", "observar"]


def firmar_decision(orden_id: str, decision: str, aprobador: str, secreto: str) -> str:
    """Genera firma HMAC-SHA256 hexadecimal para autenticar decisiones HITL en MQTT."""
    mensaje = f"{orden_id}|{decision}|{aprobador}".encode()
    return hmac.new(secreto.encode("utf-8"), mensaje, hashlib.sha256).hexdigest()


def verificar_firma_decision(decision: Decision, secreto: str) -> bool:
    """Verifica aprobador y firma HMAC-SHA256 cuando `HITL_HMAC_SECRET` está activo."""
    if not secreto:
        return True
    if not decision.aprobador or not decision.firma:
        return False
    esperada = firmar_decision(decision.orden_id, decision.decision, decision.aprobador, secreto)
    return hmac.compare_digest(decision.firma, esperada)
