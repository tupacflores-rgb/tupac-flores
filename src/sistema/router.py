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
import threading
import time
from collections.abc import Callable
from pathlib import PurePosixPath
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
from .integraciones.gemini import ClienteGemini, ErrorGemini, RespuestaGemini
from .integraciones.resiliencia import CircuitBreaker, calcular_backoff_s
from .integraciones.vision import ClienteVision, HallazgoVisual
from .seguridad.inyeccion import (
    detectar_inyeccion,
    envolver_datos_no_confiables,
    tareas_con_repuestos_bloqueados,
)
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
_MIME_POR_EXT = {
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}


def _detectar_mime_imagen(bytes_imagen: bytes, url: str = "") -> str:
    """Detecta el MIME real por firma binaria (magic bytes) con respaldo por extensión."""
    if bytes_imagen.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if bytes_imagen.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if bytes_imagen[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(bytes_imagen) >= 12 and bytes_imagen[:4] == b"RIFF" and bytes_imagen[8:12] == b"WEBP":
        return "image/webp"
    ext = PurePosixPath(url.split("?")[0]).suffix.lower()
    return _MIME_POR_EXT.get(ext, "image/jpeg")


def _es_error_transitorio_gemini(exc: ErrorGemini) -> bool:
    msg = str(exc).lower()
    return any(
        tok in msg for tok in ("http_429", "http_500", "http_502", "http_503", "http_504", "timeout_", "red_")
    )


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
        max_reintentos_nube: int = 2,
        backoff_base_s: float = 1.0,
        backoff_max_s: float = 4.0,
        esperar_fn: Callable[[float], None] = time.sleep,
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
        self._max_reintentos_nube = max(0, int(max_reintentos_nube))
        self._backoff_base_s = float(backoff_base_s)
        self._backoff_max_s = float(backoff_max_s)
        self._esperar = esperar_fn
        self._estado_hilo = threading.local()
        self.ultimo_origen = "local"

    @property
    def ultimo_origen(self) -> str:
        return str(getattr(self._estado_hilo, "ultimo_origen", "local"))

    @ultimo_origen.setter
    def ultimo_origen(self, valor: str) -> None:
        self._estado_hilo.ultimo_origen = valor

    @property
    def tiene_nube(self) -> bool:
        return self._gemini is not None or self._vision_alt is not None

    def _invocar_gemini_con_backoff(
        self,
        modelo: str,
        prompt: str,
        schema: dict[str, object],
        *,
        system_instruction: str = "",
        imagen: bytes | None = None,
        mime_type: str = "image/jpeg",
    ) -> RespuestaGemini:
        assert_gemini = self._gemini
        if assert_gemini is None:
            raise ErrorGemini("cliente_no_configurado")
        for intento in range(1, self._max_reintentos_nube + 2):
            try:
                return assert_gemini.generar_json(
                    modelo,
                    prompt,
                    schema,
                    system_instruction=system_instruction,
                    imagen=imagen,
                    mime_type=mime_type,
                )
            except ErrorGemini as exc:
                puede_reintentar = (
                    intento <= self._max_reintentos_nube
                    and _es_error_transitorio_gemini(exc)
                    and self._enlace_ok()
                )
                if not puede_reintentar:
                    raise
                espera = calcular_backoff_s(
                    intento, base_s=self._backoff_base_s, maximo_s=self._backoff_max_s
                )
                if espera > 0:
                    self._esperar(espera)
        raise ErrorGemini("reintentos_agotados")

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
        prompt_vis = PROMPTS["vision_foto"]
        cacheado = self._cache.obtener(clave_cache)
        if isinstance(cacheado, HallazgoVisual):
            self.ultimo_origen = "cache_local"
            self._registrar(
                correlation_id,
                "vision",
                "cache_local",
                self._config.gemini_modelo_vision,
                tools=[{"name": "vision_cache", "args": {"sha256": sha[:12]}}],
                costo_usd=0.0,
                ms=0,
                cache_hit=True,
                resultado={
                    "estado": cacheado.estado,
                    "severidad": cacheado.severidad,
                    "prompt_version": prompt_vis.version,
                    "prompt_sha256": prompt_vis.sha256,
                },
            )
            return cacheado

        if self._vision_alt is not None:
            return self._analizar_con_vision_alt(bytes_imagen, url, sha, clave_cache, correlation_id)

        if self._gemini is not None and self._enlace_ok():
            return self._analizar_con_gemini_vision(bytes_imagen, url, sha, clave_cache, correlation_id)

        motivo = "cliente_vision_no_configurado" if self._gemini is None else "sin_enlace"
        self.ultimo_origen = "fallback_local"
        if not self._enlace_ok():
            self._encolar_offline(
                f"vision:{correlation_id}:{sha[:12]}",
                "vision_nube",
                {"url": url, "sha256": sha, "correlation_id": correlation_id},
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

    def _analizar_con_vision_alt(
        self,
        bytes_imagen: bytes,
        url: str,
        sha: str,
        clave_cache: str,
        correlation_id: str,
    ) -> HallazgoVisual:
        vision_alt = self._vision_alt
        if vision_alt is None:
            return HallazgoVisual(estado="pendiente", severidad="desconocida", error="sin_cliente")
        t0 = time.monotonic()
        hallazgo = vision_alt.analizar_imagen(bytes_imagen)
        ms = int((time.monotonic() - t0) * 1000)
        if hallazgo.estado == "completa":
            self.ultimo_origen = "nube"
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
        self.ultimo_origen = "fallback_local"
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

    def _analizar_con_gemini_vision(
        self,
        bytes_imagen: bytes,
        url: str,
        sha: str,
        clave_cache: str,
        correlation_id: str,
    ) -> HallazgoVisual:
        prompt_vis = PROMPTS["vision_foto"]
        if not self.breaker.permitir():
            self.ultimo_origen = "fallback_local"
            self._registrar(
                correlation_id,
                "vision",
                "fallback_local",
                "determinista",
                tools=[{"name": "vision_local", "args": {"url": url, "motivo": "circuit_breaker_abierto"}}],
                resultado={"estado": "pendiente", "error": "circuit_breaker_abierto"},
            )
            return HallazgoVisual(
                estado="pendiente", severidad="desconocida", error="circuit_breaker_abierto"
            )
        modelo = self._config.gemini_modelo_vision
        mime = _detectar_mime_imagen(bytes_imagen, url)
        url_segura = envolver_datos_no_confiables(
            "url_foto", detectar_inyeccion(url or "sin_url").texto_sanitizado
        )
        sonda_reportada = False
        try:
            resp = self._invocar_gemini_con_backoff(
                modelo,
                f"Analizá esta foto del equipo.\nReferencia:\n{url_segura}",
                _SCHEMA_VISION,
                system_instruction=_SYSTEM_VISION,
                imagen=bytes_imagen,
                mime_type=mime,
            )
            self.breaker.registrar_exito()
            sonda_reportada = True
            datos = resp.datos_json if isinstance(resp.datos_json, dict) else {}
            hallazgo = HallazgoVisual(
                estado="completa",
                severidad=str(datos.get("severidad") or "desconocida"),
                objeto=str(datos.get("objeto") or "") or None,
                descripcion=str(datos.get("descripcion") or "") or None,
                respuesta=datos,
            )
            self.ultimo_origen = "nube"
            self._cache.guardar(clave_cache, hallazgo)
            self._registrar(
                correlation_id,
                "vision",
                "nube",
                resp.modelo,
                tools=[
                    {
                        "name": "gemini_vision",
                        "args": {"url": url, "sha256": sha[:12], "mime_type": mime},
                    }
                ],
                tokens_in=resp.tokens_in,
                tokens_out=resp.tokens_out,
                tokens_cached=resp.tokens_cached,
                costo_usd=resp.costo_usd,
                ms=resp.ms,
                resultado={
                    "estado": hallazgo.estado,
                    "severidad": hallazgo.severidad,
                    "prompt_version": prompt_vis.version,
                    "prompt_sha256": prompt_vis.sha256,
                },
            )
            return hallazgo
        except ErrorGemini as exc:
            self.breaker.registrar_fallo()
            sonda_reportada = True
            self.ultimo_origen = "fallback_local"
            log.warning("fallback local en visión (%s) para %s: %s", modelo, correlation_id, exc)
            self._encolar_offline(
                f"vision:{correlation_id}:{sha[:12]}",
                "vision_nube",
                {"url": url, "sha256": sha, "correlation_id": correlation_id},
            )
            self._registrar(
                correlation_id,
                "vision",
                "fallback_local",
                "determinista",
                tools=[{"name": "gemini_vision", "args": {"url": url, "error": str(exc)}}],
                resultado={
                    "estado": "pendiente",
                    "error": str(exc),
                    "prompt_version": prompt_vis.version,
                    "prompt_sha256": prompt_vis.sha256,
                },
            )
            return HallazgoVisual(estado="pendiente", severidad="desconocida", error=str(exc))
        finally:
            if not sonda_reportada:
                self.breaker.liberar_sonda()

    def _sanitizar_contexto_analisis(
        self,
        evento: dict[str, object],
        texto_contexto: str,
        equipo: str,
        evidencia_compacta: list[dict[str, object]],
        historial_compacto: list[dict[str, object]],
        codigos_validos: set[str] | None,
        errores_previos: list[str] | None,
    ) -> tuple[str, list[str]]:
        resumen_seg = detectar_inyeccion(str(evento.get("resumen") or ""))
        contexto_seg = detectar_inyeccion(texto_contexto[:500])
        patrones: set[str] = set(resumen_seg.patrones) | set(contexto_seg.patrones)
        ev_segura: list[dict[str, object]] = []
        for item in evidencia_compacta:
            tit_seg = detectar_inyeccion(str(item.get("titulo") or ""))
            txt_seg = detectar_inyeccion(str(item.get("texto") or ""))
            patrones.update(tit_seg.patrones)
            patrones.update(txt_seg.patrones)
            ev_segura.append({**item, "titulo": tit_seg.texto_sanitizado, "texto": txt_seg.texto_sanitizado})

        hist_seguro: list[dict[str, object]] = []
        for item in historial_compacto:
            av_seg = detectar_inyeccion(str(item.get("aviso") or ""))
            tr_seg = detectar_inyeccion(str(item.get("trabajo_realizado") or ""))
            patrones.update(av_seg.patrones)
            patrones.update(tr_seg.patrones)
            hist_seguro.append(
                {**item, "aviso": av_seg.texto_sanitizado, "trabajo_realizado": tr_seg.texto_sanitizado}
            )

        payload_prompt: dict[str, object] = {
            "equipo": equipo,
            "resumen_evento": resumen_seg.texto_sanitizado,
            "contexto": contexto_seg.texto_sanitizado,
            "evidencia_rag": ev_segura,
            "historial": hist_seguro,
            "tareas_validas_equipo": sorted(codigos_validos) if codigos_validos else [],
        }
        if errores_previos:
            payload_prompt["errores_revision_previa"] = list(errores_previos)
        prompt = envolver_datos_no_confiables(
            "evento_rag_historial", json.dumps(payload_prompt, ensure_ascii=False)
        )
        return prompt, sorted(patrones)

    def _validar_respuesta_nube_analisis(
        self,
        datos: dict[str, object],
        citas_disponibles: set[str],
        codigos_validos: set[str] | None,
        inyecciones: list[str],
        tareas_sensibles: frozenset[str],
        tareas_base_sintoma: set[str] | None,
    ) -> dict[str, object] | None:
        raw_tareas = datos.get("tareas_sugeridas")
        raw_citas = datos.get("citas")
        raw_causas = datos.get("causas")
        tareas = [t for t in raw_tareas if isinstance(t, str)] if isinstance(raw_tareas, list) else []
        citas = [c for c in raw_citas if isinstance(c, str)] if isinstance(raw_citas, list) else []
        causas = [c for c in raw_causas if isinstance(c, dict)] if isinstance(raw_causas, list) else []
        citas_ok = bool(citas) and all(c in citas_disponibles for c in citas)
        tareas_ok = bool(tareas) and (codigos_validos is None or all(t in codigos_validos for t in tareas))
        if not (citas_ok and tareas_ok):
            log.warning("salida nube inválida (citas_ok=%s tareas_ok=%s); cae a local", citas_ok, tareas_ok)
            return None

        # Guardrail anti-inyección (C-04): no permitir que la nube introduzca tareas con repuestos bloqueados
        # (ej. T-B-VAL -> TX-VAL-KIT) si hubo inyección o no están respaldadas por síntomas físicos locales.
        sensibles_sugeridas = [t for t in tareas if t in tareas_sensibles]
        if sensibles_sugeridas:
            no_respaldada = tareas_base_sintoma is not None and any(
                t not in tareas_base_sintoma for t in sensibles_sugeridas
            )
            if inyecciones or no_respaldada:
                log.warning(
                    "tarea sensible %s bloqueada por guardrail anti-inyección (inyecciones=%s)",
                    sensibles_sugeridas,
                    inyecciones,
                )
                return None

        return {
            "causas": causas,
            "tareas_sugeridas": tareas,
            "citas": citas,
            "repuestos_sugeridos": [],
        }

    def _intentar_analisis_nube(
        self,
        prompt: str,
        citas_disponibles: set[str],
        codigos_validos: set[str] | None,
        inyecciones: list[str],
        tools_ctx: list[dict[str, object]],
        correlation_id: str,
        tareas_sensibles: frozenset[str],
        tareas_base_sintoma: set[str] | None,
    ) -> dict[str, object] | None:
        prompt_info = PROMPTS["analisis_escalado"]
        modelos_intento = [self._config.gemini_modelo_analisis]
        if self._config.gemini_modelo_escalamiento != self._config.gemini_modelo_analisis:
            modelos_intento.append(self._config.gemini_modelo_escalamiento)

        for idx, modelo in enumerate(modelos_intento):
            try:
                resp = self._invocar_gemini_con_backoff(
                    modelo, prompt, _SCHEMA_ANALISIS, system_instruction=_SYSTEM_ANALISIS
                )
                self.breaker.registrar_exito()
                datos = dict(resp.datos_json) if isinstance(resp.datos_json, dict) else {}
                confianza = str(datos.get("confianza") or "media")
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
                            "prompt_version": prompt_info.version,
                            "prompt_sha256": prompt_info.sha256,
                            "inyeccion_detectada": inyecciones,
                        },
                    )
                    continue
                propuesta = self._validar_respuesta_nube_analisis(
                    datos,
                    citas_disponibles,
                    codigos_validos,
                    inyecciones,
                    tareas_sensibles,
                    tareas_base_sintoma,
                )
                if propuesta is None:
                    return None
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
                        "tareas_sugeridas": propuesta["tareas_sugeridas"],
                        "citas": propuesta["citas"],
                        "prompt_version": prompt_info.version,
                        "prompt_sha256": prompt_info.sha256,
                        "inyeccion_detectada": inyecciones,
                    },
                )
                return propuesta
            except ErrorGemini as exc:
                self.breaker.registrar_fallo()
                log.warning("error Gemini (%s) en análisis de %s: %s", modelo, correlation_id, exc)
        return None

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
        materiales: dict | None = None,
        errores_previos: list[str] | None = None,
        tareas_base_sintoma: set[str] | None = None,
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

        tools_ctx: list[dict[str, object]] = [
            {
                "name": "buscar_manuales",
                "args": {
                    "equipo": equipo,
                    "fragmentos_in": stats_comp["fragmentos_antes"],
                    "fragmentos_out": stats_comp["fragmentos_despues"],
                    "reduccion_pct": stats_comp["reduccion_pct"],
                },
            },
            {"name": "historial_ordenes", "args": {"equipo": equipo, "ordenes": len(historial_compacto)}},
        ]

        prompt_info = PROMPTS["analisis_escalado"]
        clave_cache = clave_canonica(
            "analisis",
            self._config.gemini_modelo_analisis,
            prompt_info.sha256,
            equipo,
            texto_contexto.strip().lower(),
            sorted(citas_disponibles),
            historial_compacto,
            sorted(tareas_base_sintoma) if tareas_base_sintoma is not None else None,
        )
        if not errores_previos:
            cacheado = self._cache.obtener(clave_cache)
            if isinstance(cacheado, tuple) and len(cacheado) == 2:
                prop_cache, ev_cache = cacheado
                self.ultimo_origen = "cache_local"
                self._registrar(
                    correlation_id,
                    "analisis",
                    "cache_local",
                    self._config.gemini_modelo_analisis,
                    tools=tools_ctx,
                    costo_usd=0.0,
                    ms=0,
                    cache_hit=True,
                    resultado={
                        "tareas_sugeridas": prop_cache.get("tareas_sugeridas", []),
                        "prompt_version": prompt_info.version,
                        "prompt_sha256": prompt_info.sha256,
                    },
                )
                return dict(prop_cache), list(ev_cache)

        if self._gemini is not None and self._enlace_ok() and evidencia_compacta and self.breaker.permitir():
            try:
                prompt, inyecciones = self._sanitizar_contexto_analisis(
                    evento,
                    texto_contexto,
                    equipo,
                    evidencia_compacta,
                    historial_compacto,
                    codigos_validos,
                    errores_previos,
                )
                propuesta = self._intentar_analisis_nube(
                    prompt,
                    citas_disponibles,
                    codigos_validos,
                    inyecciones,
                    tools_ctx,
                    correlation_id,
                    tareas_con_repuestos_bloqueados(materiales),
                    tareas_base_sintoma,
                )
            except Exception:
                self.breaker.liberar_sonda()
                raise
            if propuesta is not None:
                self.ultimo_origen = "nube"
                self._cache.guardar(clave_cache, (propuesta, evidencia_rag))
                return propuesta, evidencia_rag

        t0 = time.monotonic()
        propuesta_local, evidencia_local = fallback_fn()
        propuesta_dict = (
            propuesta_local.model_dump(mode="python")
            if isinstance(propuesta_local, BaseModel)
            else dict(propuesta_local)
        )
        ms = int((time.monotonic() - t0) * 1000)

        self.ultimo_origen = "fallback_local"
        if not self._enlace_ok():
            self._encolar_offline(
                f"analisis:{correlation_id}",
                "analisis_nube",
                {
                    "evento": evento,
                    "equipo": equipo,
                    "texto_contexto": texto_contexto,
                    "correlation_id": correlation_id,
                },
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
