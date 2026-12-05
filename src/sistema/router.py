"""Router de modelos con escalamiento y fallback local automático (Módulos 4.1–4.4).

Principio de diseño:
  - Lo frecuente y crítico en tiempo real (transcripción ASR, alerta S1–S4, extracción/respuesta
    determinista + respaldo qwen3.5:2b-q4_K_M, reglas y cierres) corre siempre en la PC de planta.
  - Las tareas de mayor complejidad semántica o multimodal (análisis de escalados y visión de fotos)
    se envían a la nube (Google Gemini) cuando `enlace_ok` y `GOOGLE_API_KEY` están disponibles, con
    escalamiento de `gemini-3.5-flash-lite` a `gemini-3.5-flash` cuando hace falta.
  - Si el enlace cae, falta la clave o la nube falla (`429`, `503`, timeout o salida inválida), el router
    degrada automáticamente al camino local determinista y encola el pendiente en la cola FIFO.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable
from typing import Protocol

from pydantic import BaseModel

from .config import Config
from .control.auditoria import RegistroDecisiones
from .control.costos import (
    CacheResultados,
    clave_canonica,
    compactar_evidencia_rag,
    compactar_historial,
)
from .control.observabilidad import RegistroMetricas
from .integraciones.gemini import ClienteGemini, ErrorGemini
from .integraciones.resiliencia import CircuitBreaker
from .integraciones.vision import ClienteVision, HallazgoVisual
from .seguridad.inyeccion import detectar_inyeccion, envolver_datos_no_confiables
from .sincronizacion import Sincronizacion
from .versionado import PROMPTS, SYSTEM_ANALISIS_TEXTO, SYSTEM_VISION_TEXTO

log = logging.getLogger("sistema.router")

POLITICA_TAREAS: dict[str, dict[str, str]] = {
    "transcripcion": {
        "local": "faster-whisper-small",
        "nube": "gemini-3.5-transcribe",
        "estrategia": "siempre_local",
        "justificacion": "La alerta de seguridad exige <30 s reales aun con el enlace caído.",
    },
    "alerta": {
        "local": "determinista",
        "nube": "-",
        "estrategia": "siempre_local",
        "justificacion": "Cero falsas alarmas ni latencia de red en detección S1–S4.",
    },
    "extraccion": {
        "local": "determinista -> qwen3.5:2b-q4_K_M",
        "nube": "gemini-3.5-flash-lite",
        "estrategia": "local_con_respaldo",
        "justificacion": "Alta frecuencia y latencia interactiva en tablet sin costo por token.",
    },
    "respuesta": {
        "local": "determinista -> qwen3.5:2b-q4_K_M",
        "nube": "gemini-3.5-flash-lite",
        "estrategia": "local_con_respaldo",
        "justificacion": "Plantillas acotadas del operador virtual; degradación cero sin enlace.",
    },
    "analisis": {
        "local": "determinista+rag",
        "nube": "gemini-3.5-flash-lite -> gemini-3.5-flash",
        "estrategia": "nube_con_escalamiento_y_fallback_local",
        "justificacion": "Menor frecuencia (~12 % de notas) y mayor beneficio de razonamiento sobre RAG.",
    },
    "vision": {
        "local": "determinista (pendiente/metadatos)",
        "nube": "gemini-3.5-flash-lite",
        "estrategia": "nube_con_fallback_local",
        "justificacion": "El host local de 4 CPU / 8 GB sin GPU no aloja un VLM pesado adicional.",
    },
    "cierre": {
        "local": "determinista",
        "nube": "gemini-3.5-flash-lite",
        "estrategia": "siempre_local",
        "justificacion": "Reglas contractuales y comparación exacta de cantidades y montos.",
    },
}

_SCHEMA_VISION: dict[str, object] = {
    "type": "object",
    "properties": {
        "severidad": {"type": "string", "enum": ["normal", "leve", "media", "grave", "desconocida"]},
        "objeto": {"type": "string"},
        "descripcion": {"type": "string"},
    },
    "required": ["severidad", "objeto", "descripcion"],
}

_SCHEMA_ANALISIS: dict[str, object] = {
    "type": "object",
    "properties": {
        "confianza": {"type": "string", "enum": ["alta", "media", "baja"]},
        "causas": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "descripcion": {"type": "string"},
                    "cita": {"type": "string"},
                    "evidencia": {"type": "string"},
                },
                "required": ["descripcion", "cita", "evidencia"],
            },
        },
        "tareas_sugeridas": {"type": "array", "items": {"type": "string"}, "minItems": 1},
        "citas": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["confianza", "causas", "tareas_sugeridas", "citas"],
}

_SYSTEM_VISION = SYSTEM_VISION_TEXTO

_SYSTEM_ANALISIS = SYSTEM_ANALISIS_TEXTO


class ClienteAnalisisProtocol(Protocol):
    def analizar_imagen(self, bytes_imagen: bytes) -> HallazgoVisual: ...


class RouterModelos:
    """Rutea cada tarea entre ejecución local, nube con escalamiento y fallback determinista."""

    def __init__(
        self,
        config: Config,
        enlace_ok: Callable[[], bool],
        cliente_gemini: ClienteGemini | None = None,
        cliente_vision_alt: ClienteVision | None = None,
        registro: RegistroDecisiones | None = None,
        sincronizacion: Sincronizacion | None = None,
        cache: CacheResultados | None = None,
        circuit_breaker: CircuitBreaker | None = None,
        metricas: RegistroMetricas | None = None,
    ):
        self._config = config
        self._enlace_ok = enlace_ok
        self._gemini = cliente_gemini
        self._vision_alt = cliente_vision_alt
        self._registro = registro
        self._sync = sincronizacion
        self._cache = cache or CacheResultados(max_items=256, ttl_s=3600.0)
        self.breaker = circuit_breaker or CircuitBreaker(umbral_fallos=3, ventana_enfriamiento_s=30.0)
        self._metricas = metricas

    def _registrar(
        self,
        correlation_id: str,
        tarea: str,
        destino: str,
        modelo: str,
        *,
        tools: list[dict[str, object]] | None = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
        tokens_cached: int = 0,
        costo_usd: float | None = None,
        ms: int = 0,
        cache_hit: bool = False,
        resultado: dict[str, object] | None = None,
    ) -> None:
        if self._metricas is not None:
            if destino == "nube":
                self._metricas.incrementar("router_llamadas_nube")
            elif destino == "fallback_local":
                self._metricas.incrementar("router_fallbacks_locales")
            elif destino == "cache_local":
                self._metricas.incrementar("router_cache_hits")
            if ms > 0:
                self._metricas.observar_ms(f"router_{tarea}", float(ms))
        if self._registro is None:
            return
        self._registro.registrar(
            correlation_id,
            tarea,
            destino,
            modelo,
            tools=tools,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            tokens_cached=tokens_cached,
            costo_usd=costo_usd,
            ms=ms,
            cache_hit=cache_hit,
            resultado=resultado,
        )

    def _encolar_offline(self, clave: str, tipo: str, payload: dict[str, object]) -> None:
        if self._sync is not None and not self._enlace_ok():
            self._sync.registrar(clave, tipo=tipo, payload=payload)

    def analizar_imagen(
        self,
        bytes_imagen: bytes,
        url: str = "",
        correlation_id: str = "?",
    ) -> HallazgoVisual:
        if not bytes_imagen:
            raise ValueError("bytes_imagen no puede estar vacío")

        sha = hashlib.sha256(bytes_imagen).hexdigest()
        clave_cache = clave_canonica("vision", sha)
        cacheado = self._cache.obtener(clave_cache)
        if isinstance(cacheado, HallazgoVisual):
            self._registrar(
                correlation_id,
                "vision",
                "cache_local",
                self._config.gemini_modelo_vision,
                tools=[{"name": "vision_cache", "args": {"sha256": sha[:12]}}],
                costo_usd=0.0,
                ms=0,
                cache_hit=True,
                resultado={"estado": cacheado.estado, "severidad": cacheado.severidad},
            )
            return cacheado

        if self._vision_alt is not None:
            t0 = time.monotonic()
            hallazgo = self._vision_alt.analizar_imagen(bytes_imagen)
            ms = int((time.monotonic() - t0) * 1000)
            if hallazgo.estado == "completa":
                self._cache.guardar(clave_cache, hallazgo)
                self._registrar(
                    correlation_id,
                    "vision",
                    "nube",
                    "nvidia-vision",
                    tools=[{"name": "nvidia_vision", "args": {"url": url, "bytes": len(bytes_imagen)}}],
                    ms=ms,
                    resultado={"estado": hallazgo.estado, "severidad": hallazgo.severidad},
                )
                return hallazgo
            self._registrar(
                correlation_id,
                "vision",
                "fallback_local",
                "determinista",
                tools=[{"name": "nvidia_vision", "args": {"url": url, "error": hallazgo.error}}],
                ms=ms,
                resultado={"estado": hallazgo.estado, "error": hallazgo.error},
            )
            return hallazgo

        if self._gemini is not None and self._enlace_ok():
            if not self.breaker.permitir():
                self._registrar(
                    correlation_id,
                    "vision",
                    "fallback_local",
                    "determinista",
                    tools=[
                        {"name": "vision_local", "args": {"url": url, "motivo": "circuit_breaker_abierto"}}
                    ],
                    resultado={"estado": "pendiente", "error": "circuit_breaker_abierto"},
                )
                return HallazgoVisual(
                    estado="pendiente", severidad="desconocida", error="circuit_breaker_abierto"
                )
            modelo = self._config.gemini_modelo_vision
            try:
                resp = self._gemini.generar_json(
                    modelo,
                    f"Analizá esta foto del equipo (referencia: {url or 'sin_url'}).",
                    _SCHEMA_VISION,
                    system_instruction=_SYSTEM_VISION,
                    imagen=bytes_imagen,
                    mime_type="image/jpeg",
                )
                self.breaker.registrar_exito()
                datos = resp.datos_json if isinstance(resp.datos_json, dict) else {}
                hallazgo = HallazgoVisual(
                    estado="completa",
                    severidad=str(datos.get("severidad") or "desconocida"),
                    objeto=str(datos.get("objeto") or "") or None,
                    descripcion=str(datos.get("descripcion") or "") or None,
                    respuesta=datos,
                )
                self._cache.guardar(clave_cache, hallazgo)
                self._registrar(
                    correlation_id,
                    "vision",
                    "nube",
                    resp.modelo,
                    tools=[{"name": "gemini_vision", "args": {"url": url, "sha256": sha[:12]}}],
                    tokens_in=resp.tokens_in,
                    tokens_out=resp.tokens_out,
                    tokens_cached=resp.tokens_cached,
                    costo_usd=resp.costo_usd,
                    ms=resp.ms,
                    resultado={"estado": hallazgo.estado, "severidad": hallazgo.severidad},
                )
                return hallazgo
            except ErrorGemini as exc:
                self.breaker.registrar_fallo()
                log.warning("fallback local en visión (%s) para %s: %s", modelo, correlation_id, exc)
                self._encolar_offline(
                    f"vision:{correlation_id}:{sha[:12]}",
                    "vision_nube",
                    {"url": url, "sha256": sha},
                )
                self._registrar(
                    correlation_id,
                    "vision",
                    "fallback_local",
                    "determinista",
                    tools=[{"name": "gemini_vision", "args": {"url": url, "error": str(exc)}}],
                    resultado={"estado": "pendiente", "error": str(exc)},
                )
                return HallazgoVisual(estado="pendiente", severidad="desconocida", error=str(exc))

        motivo = "cliente_vision_no_configurado" if self._gemini is None else "sin_enlace"
        if not self._enlace_ok():
            self._encolar_offline(
                f"vision:{correlation_id}:{sha[:12]}",
                "vision_nube",
                {"url": url, "sha256": sha},
            )
        self._registrar(
            correlation_id,
            "vision",
            "fallback_local",
            "determinista",
            tools=[{"name": "vision_local", "args": {"url": url, "motivo": motivo}}],
            resultado={"estado": "pendiente", "error": motivo},
        )
        return HallazgoVisual(estado="pendiente", severidad="desconocida", error=motivo)

    def analizar_escalado(
        self,
        evento: dict[str, object],
        evidencia_rag: list[dict[str, object]],
        *,
        texto_contexto: str,
        equipo: str,
        historial: list[dict[str, object]],
        fallback_fn: Callable[[], tuple[dict[str, object], list[dict[str, object]]]],
        codigos_validos: set[str] | None = None,
        correlation_id: str = "?",
    ) -> tuple[dict[str, object], list[dict[str, object]]]:
        """Rutea el análisis de escalado: caché -> Gemini (lite -> escalamiento) -> fallback local."""
        evidencia_compacta, stats_comp = compactar_evidencia_rag(
            evidencia_rag, max_fragmentos=3, max_chars=450
        )
        historial_compacto = compactar_historial(historial, max_ordenes=4)
        citas_disponibles = {
            str(item.get("cita")) for item in evidencia_rag if isinstance(item.get("cita"), str)
        }
        for item in historial_compacto:
            if item.get("id"):
                citas_disponibles.add(f"historial {item['id']}")

        tools_ctx = [
            {
                "name": "rag_buscar",
                "args": {
                    "equipo": equipo,
                    "fragmentos_in": stats_comp["fragmentos_antes"],
                    "fragmentos_out": stats_comp["fragmentos_despues"],
                    "reduccion_pct": stats_comp["reduccion_pct"],
                },
            },
            {"name": "historial_ordenes", "args": {"equipo": equipo, "ordenes": len(historial_compacto)}},
        ]

        clave_cache = clave_canonica(
            "analisis",
            equipo,
            texto_contexto.strip().lower(),
            sorted(citas_disponibles),
        )
        cacheado = self._cache.obtener(clave_cache)
        if isinstance(cacheado, tuple) and len(cacheado) == 2:
            prop_cache, ev_cache = cacheado
            self._registrar(
                correlation_id,
                "analisis",
                "cache_local",
                self._config.gemini_modelo_analisis,
                tools=tools_ctx,
                costo_usd=0.0,
                ms=0,
                cache_hit=True,
                resultado={"tareas_sugeridas": prop_cache.get("tareas_sugeridas", [])},
            )
            return dict(prop_cache), list(ev_cache)

        if self._gemini is not None and self._enlace_ok() and evidencia_compacta and self.breaker.permitir():
            resumen_seg = detectar_inyeccion(str(evento.get("resumen") or ""))
            contexto_seg = detectar_inyeccion(texto_contexto[:500])
            ev_segura = [
                {
                    **item,
                    "titulo": detectar_inyeccion(str(item.get("titulo") or "")).texto_sanitizado,
                    "texto": detectar_inyeccion(str(item.get("texto") or "")).texto_sanitizado,
                }
                for item in evidencia_compacta
            ]
            hist_seguro = [
                {
                    **item,
                    "aviso": detectar_inyeccion(str(item.get("aviso") or "")).texto_sanitizado,
                    "trabajo_realizado": detectar_inyeccion(
                        str(item.get("trabajo_realizado") or "")
                    ).texto_sanitizado,
                }
                for item in historial_compacto
            ]
            inyecciones = sorted(
                set(resumen_seg.patrones)
                | set(contexto_seg.patrones)
                | {
                    p
                    for item in evidencia_compacta
                    for p in detectar_inyeccion(str(item.get("texto") or "")).patrones
                }
                | {
                    p
                    for item in historial_compacto
                    for p in detectar_inyeccion(
                        f"{item.get('aviso') or ''} {item.get('trabajo_realizado') or ''}"
                    ).patrones
                }
            )
            prompt_json = json.dumps(
                {
                    "equipo": equipo,
                    "resumen_evento": resumen_seg.texto_sanitizado,
                    "contexto": contexto_seg.texto_sanitizado,
                    "evidencia_rag": ev_segura,
                    "historial": hist_seguro,
                    "tareas_validas_equipo": sorted(codigos_validos) if codigos_validos else [],
                },
                ensure_ascii=False,
            )
            prompt = envolver_datos_no_confiables("evento_rag_historial", prompt_json)
            version_prompt = PROMPTS["analisis_escalado"].version
            modelos_intento = [self._config.gemini_modelo_analisis]
            if self._config.gemini_modelo_escalamiento != self._config.gemini_modelo_analisis:
                modelos_intento.append(self._config.gemini_modelo_escalamiento)

            for idx, modelo in enumerate(modelos_intento):
                try:
                    resp = self._gemini.generar_json(
                        modelo,
                        prompt,
                        _SCHEMA_ANALISIS,
                        system_instruction=_SYSTEM_ANALISIS,
                    )
                    self.breaker.registrar_exito()
                    datos = dict(resp.datos_json) if isinstance(resp.datos_json, dict) else {}
                    confianza = str(datos.get("confianza") or "media")
                    # Si el modelo chico reporta baja confianza y existe tier superior, escala.
                    if confianza == "baja" and idx + 1 < len(modelos_intento):
                        self._registrar(
                            correlation_id,
                            "analisis",
                            "nube_escalada",
                            resp.modelo,
                            tools=tools_ctx,
                            tokens_in=resp.tokens_in,
                            tokens_out=resp.tokens_out,
                            tokens_cached=resp.tokens_cached,
                            costo_usd=resp.costo_usd,
                            ms=resp.ms,
                            resultado={
                                "confianza": confianza,
                                "escala_a": modelos_intento[idx + 1],
                                "prompt_version": version_prompt,
                                "inyeccion_detectada": inyecciones,
                            },
                        )
                        continue

                    tareas = [str(t) for t in datos.get("tareas_sugeridas", []) if isinstance(t, str)]
                    citas = [str(c) for c in datos.get("citas", []) if isinstance(c, str)]
                    causas = [c for c in datos.get("causas", []) if isinstance(c, dict)]
                    citas_ok = bool(citas) and all(c in citas_disponibles for c in citas)
                    tareas_ok = bool(tareas) and (
                        codigos_validos is None or all(t in codigos_validos for t in tareas)
                    )
                    if citas_ok and tareas_ok:
                        propuesta = {
                            "causas": causas,
                            "tareas_sugeridas": tareas,
                            "citas": citas,
                            "repuestos_sugeridos": [],
                        }
                        self._cache.guardar(clave_cache, (propuesta, evidencia_rag))
                        self._registrar(
                            correlation_id,
                            "analisis",
                            "nube",
                            resp.modelo,
                            tools=tools_ctx,
                            tokens_in=resp.tokens_in,
                            tokens_out=resp.tokens_out,
                            tokens_cached=resp.tokens_cached,
                            costo_usd=resp.costo_usd,
                            ms=resp.ms,
                            resultado={
                                "tareas_sugeridas": tareas,
                                "citas": citas,
                                "prompt_version": version_prompt,
                                "inyeccion_detectada": inyecciones,
                            },
                        )
                        return propuesta, evidencia_rag
                    log.warning(
                        "salida nube inválida para %s (citas_ok=%s tareas_ok=%s); cae a local",
                        correlation_id,
                        citas_ok,
                        tareas_ok,
                    )
                    break
                except ErrorGemini as exc:
                    self.breaker.registrar_fallo()
                    log.warning("error Gemini (%s) en análisis de %s: %s", modelo, correlation_id, exc)
                    continue

        t0 = time.monotonic()
        propuesta_local, evidencia_local = fallback_fn()
        if isinstance(propuesta_local, BaseModel):
            propuesta_dict = propuesta_local.model_dump(mode="python")
        else:
            propuesta_dict = dict(propuesta_local)
        ms = int((time.monotonic() - t0) * 1000)

        if not self._enlace_ok():
            self._encolar_offline(
                f"analisis:{correlation_id}",
                "analisis_nube",
                {"evento_id": evento.get("id"), "equipo": equipo},
            )
        self._registrar(
            correlation_id,
            "analisis",
            "fallback_local",
            "determinista+rag",
            tools=tools_ctx,
            ms=ms,
            resultado={"tareas_sugeridas": propuesta_dict.get("tareas_sugeridas", [])},
        )
        return propuesta_dict, evidencia_local
