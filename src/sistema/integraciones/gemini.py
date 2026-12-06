"""Cliente HTTP para Google Gemini API (`v1/interactions`) con salida JSON estructurada."""

from __future__ import annotations

import base64
import json
import logging
import time
from dataclasses import dataclass

import httpx

from ..control.costos import calcular_costo_usd

log = logging.getLogger("sistema.gemini")

INTERACTIONS_URL = "https://generativelanguage.googleapis.com/v1/interactions"


class ErrorGemini(RuntimeError):
    """Error controlado al consultar la API de Google Gemini."""


@dataclass(frozen=True)
class RespuestaGemini:
    texto: str
    datos_json: dict[str, object] | list[object]
    modelo: str
    tokens_in: int
    tokens_out: int
    tokens_cached: int
    costo_usd: float
    ms: int


class ClienteGemini:
    """Cliente minimalista sobre `v1/interactions`; respeta `HTTP(S)_PROXY` para pasar por `enlace:3128`."""

    def __init__(
        self,
        api_key: str,
        base_url: str = INTERACTIONS_URL,
        timeout_s: float = 20.0,
        http: httpx.Client | None = None,
    ):
        limpia = api_key.strip()
        if not limpia:
            raise ValueError("GOOGLE_API_KEY no puede estar vacía")
        self._api_key = limpia
        self._base_url = base_url.strip() or INTERACTIONS_URL
        self._timeout_s = float(timeout_s)
        self._owns_http = http is None
        self._http = http if http is not None else httpx.Client(trust_env=True)

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    @staticmethod
    def _extraer_texto(datos: dict[str, object]) -> str:
        pasos = datos.get("steps")
        if not isinstance(pasos, list):
            raise ErrorGemini("respuesta_sin_steps")
        partes: list[str] = []
        for paso in pasos:
            if not isinstance(paso, dict) or paso.get("type") != "model_output":
                continue
            contenido = paso.get("content")
            if not isinstance(contenido, list):
                continue
            for item in contenido:
                if (
                    isinstance(item, dict)
                    and item.get("type") == "text"
                    and isinstance(item.get("text"), str)
                ):
                    partes.append(item["text"])
        texto = "".join(partes).strip()
        if not texto:
            raise ErrorGemini("respuesta_sin_texto")
        return texto

    @staticmethod
    def _construir_entrada(
        prompt_usuario: str,
        imagen: bytes | None,
        mime_type: str,
    ) -> object:
        if imagen is None:
            return prompt_usuario
        return [
            {
                "type": "user_input",
                "content": [
                    {"type": "text", "text": prompt_usuario},
                    {
                        "type": "image",
                        "data": base64.b64encode(imagen).decode("ascii"),
                        "mime_type": mime_type,
                    },
                ],
            }
        ]

    def _post_json(self, cuerpo: dict[str, object]) -> dict[str, object]:
        try:
            respuesta = self._http.post(
                self._base_url,
                headers={"x-goog-api-key": self._api_key},
                json=cuerpo,
                timeout=self._timeout_s,
            )
            respuesta.raise_for_status()
            bruto = respuesta.json()
        except httpx.TimeoutException as exc:
            raise ErrorGemini(f"timeout_{self._timeout_s:g}s") from exc
        except httpx.HTTPStatusError as exc:
            raise ErrorGemini(f"http_{exc.response.status_code}") from exc
        except httpx.RequestError as exc:
            raise ErrorGemini(f"red_{type(exc).__name__}") from exc
        except ValueError as exc:
            raise ErrorGemini("respuesta_json_invalida") from exc
        if not isinstance(bruto, dict):
            raise ErrorGemini("respuesta_no_objeto")
        return bruto

    def generar_json(
        self,
        modelo: str,
        prompt_usuario: str,
        schema: dict[str, object],
        *,
        system_instruction: str = "",
        imagen: bytes | None = None,
        mime_type: str = "image/jpeg",
    ) -> RespuestaGemini:
        if imagen is not None and not imagen:
            raise ValueError("imagen no puede estar vacía")

        cuerpo: dict[str, object] = {
            "model": modelo,
            "input": self._construir_entrada(prompt_usuario, imagen, mime_type),
            "response_format": {
                "type": "text",
                "mime_type": "application/json",
                "schema": schema,
            },
            "store": False,
        }
        if system_instruction:
            cuerpo["system_instruction"] = system_instruction

        t0 = time.monotonic()
        bruto = self._post_json(cuerpo)
        texto = self._extraer_texto(bruto)
        try:
            datos_json = json.loads(texto)
        except ValueError as exc:
            raise ErrorGemini("salida_modelo_no_json") from exc
        if not isinstance(datos_json, (dict, list)):
            raise ErrorGemini("salida_json_tipo_invalido")

        raw_usage = bruto.get("usage")
        uso: dict[str, object] = raw_usage if isinstance(raw_usage, dict) else {}
        tokens_in = int(uso.get("total_input_tokens") or 0)  # type: ignore[call-overload]
        tokens_out = int(uso.get("total_output_tokens") or 0)  # type: ignore[call-overload]
        tokens_cached = int(uso.get("total_cached_tokens") or 0)  # type: ignore[call-overload]
        ms = int((time.monotonic() - t0) * 1000)
        costo = calcular_costo_usd(modelo, tokens_in, tokens_out, tokens_cached)

        return RespuestaGemini(
            texto=texto,
            datos_json=datos_json,
            modelo=modelo,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            tokens_cached=tokens_cached,
            costo_usd=costo,
            ms=ms,
        )
