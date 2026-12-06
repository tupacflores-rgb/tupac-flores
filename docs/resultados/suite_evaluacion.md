# Suite de Evaluación Unificada (Módulo 5.4)

- **Modo:** `reducida_ci` · **Estado:** `APRUEBA` (umbral `>= 90%`)
- **Generado:** `2026-12-06T01:17:00.871218+00:00`

## Resultados modo reducido (CI)

- **Acierto global:** **`100.0%`** (59/59)

| Bloque | Casos | Acierto | Latencia p50 |
|---|---:|---:|---:|
| `tareas_tp3_local` | 36 | 100.0% | 0.50 ms |
| `historial_fallas` | 11 | 100.0% | 0.02 ms |
| `cierres_contrato` | 2 | 100.0% | 0.04 ms |
| `seguridad_inyeccion` | 10 | 100.0% | 2.44 ms |

## Proyección de costos nube (1.000 notas / 120 órdenes)

- **Híbrida (planta + escalados/fotos Gemini):** **`$0.0901 USD`** (`$0.0000`/nota, `$0.000751`/orden)
- **Degradada offline:** **`$0.0000 USD`**

## Versiones activas de prompts y modelos

| Tipo | Identificador | Modelo / Versión | Hash / Config |
|---|---|---|---|
| Prompt | `extraccion_parte` | `v1.2.0` | `sha256:334abea1ec15caf6` |
| Prompt | `vision_foto` | `v1.1.0` | `sha256:0ff6c54123657950` |
| Prompt | `analisis_escalado` | `v1.1.0` | `sha256:a1750797dc6b154c` |
| Modelo | `asr` | `Systran/faster-whisper-small` (`rev:536b0662 / faster-whisper==1.1.0`) | int8, 2.0 CPU, 2 carriles (seguridad=beam1, completa=beam5) |
| Modelo | `embeddings` | `intfloat/multilingual-e5-small` (`rev:614241f6 / onnxruntime==1.20.1`) | 0.25 CPU, 384 dim, prefijos query:/passage:, pgvector + BM25 |
| Modelo | `llm_respaldo` | `qwen3.5:2b-q4_K_M` (`ollama:0.40.15 / manifest:sha256:2fcba4e0`) | 0.75 CPU, temperature=0, think=false, num_ctx=2048, JSON schema |
| Modelo | `nube_primario` | `gemini-3.5-flash-lite` (`v1/interactions`) | JSON schema estricto, store=false, proxy enlace:3128 |
| Modelo | `nube_escalamiento` | `gemini-3.5-flash` (`v1/interactions`) | JSON schema estricto, store=false, escalado por confianza='baja' |
