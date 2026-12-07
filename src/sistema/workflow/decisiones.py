"""Contratos MQTT y autenticación HMAC-SHA256 para las decisiones humanas del workflow."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    orden_id: str = Field(min_length=1)
    decision: str
    aprobador: str | None = Field(default=None, min_length=1)
    ts: str | None = Field(default=None, min_length=10)
    nonce: str | None = Field(default=None, min_length=8, max_length=128)
    firma: str | None = Field(default=None, min_length=16)


class DecisionPlanificador(Decision):
    decision: Literal["aprobada", "rechazada"]


class DecisionSupervisor(Decision):
    decision: Literal["cerrar"]


class DecisionInspector(Decision):
    decision: Literal["certificar", "observar"]


def _payload_firma(
    orden_id: str,
    decision: str,
    aprobador: str,
    *,
    rol: str | None = None,
    ts: str | None = None,
    nonce: str | None = None,
) -> bytes:
    if rol is not None or ts is not None or nonce is not None:
        return json.dumps(
            {
                "v": 2,
                "rol": rol or "",
                "orden_id": orden_id,
                "decision": decision,
                "aprobador": aprobador,
                "ts": ts or "",
                "nonce": nonce or "",
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    if "|" in orden_id or "|" in decision or "|" in aprobador:
        raise ValueError("orden_id, decision y aprobador no pueden contener '|'")
    return f"{orden_id}|{decision}|{aprobador}".encode()


def firmar_decision(
    orden_id: str,
    decision: str,
    aprobador: str,
    secreto: str,
    *,
    rol: str | None = None,
    ts: str | None = None,
    nonce: str | None = None,
) -> str:
    """Genera firma HMAC-SHA256 hexadecimal para autenticar decisiones HITL en MQTT."""
    mensaje = _payload_firma(orden_id, decision, aprobador, rol=rol, ts=ts, nonce=nonce)
    return hmac.new(secreto.encode("utf-8"), mensaje, hashlib.sha256).hexdigest()


def _ts_en_ventana(ts_str: str, ventana_s: int, ahora_fn: Callable[[], datetime]) -> bool:
    try:
        dt = datetime.fromisoformat(ts_str)
    except ValueError:
        return False
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    ahora = ahora_fn()
    if ahora.tzinfo is None:
        ahora = ahora.replace(tzinfo=UTC)
    return abs((ahora - dt).total_seconds()) <= max(1, int(ventana_s))


def verificar_firma_decision(
    decision: Decision,
    secreto: str,
    *,
    rol: str | None = None,
    ventana_s: int = 300,
    ahora_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> bool:
    """Verifica aprobador, ventana temporal (si `ts` está presente) y firma HMAC-SHA256."""
    if not secreto:
        return True
    if not decision.aprobador or not decision.firma:
        return False
    if decision.ts is not None and not _ts_en_ventana(decision.ts, ventana_s, ahora_fn):
        return False
    # Si se provee `ts` o `nonce`, exige firma v2 con separación de dominio por rol.
    if decision.ts is not None or decision.nonce is not None:
        esperada = firmar_decision(
            decision.orden_id,
            decision.decision,
            decision.aprobador,
            secreto,
            rol=rol,
            ts=decision.ts,
            nonce=decision.nonce,
        )
        return hmac.compare_digest(decision.firma, esperada)
    # Compatibilidad con firmas sin ts/nonce (bloquea inyección de delimitador '|').
    if "|" in decision.orden_id or "|" in decision.decision or "|" in decision.aprobador:
        return False
    if rol is not None:
        esperada_v2 = firmar_decision(
            decision.orden_id,
            decision.decision,
            decision.aprobador,
            secreto,
            rol=rol,
        )
        if hmac.compare_digest(decision.firma, esperada_v2):
            return True
    esperada_legacy = firmar_decision(decision.orden_id, decision.decision, decision.aprobador, secreto)
    return hmac.compare_digest(decision.firma, esperada_legacy)
