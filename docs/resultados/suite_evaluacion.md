# Suite de Evaluación Unificada (Módulo 5.4)

- **Modo:** `completa` · **Estado:** `APRUEBA` (umbral `>= 90%`)
- **Generado:** `2026-12-07T17:55:56.905235+00:00`

## Resultados por componente sobre datos reales

| Componente | Dataset / Alcance | Métrica principal | Latencia p50 / p95 | Costo corrida |
|---|---|---:|---:|---:|
| Partes (extr. / resp. / S1-S4 / RAG) | `tareas_tp3.json` (36 casos) | **100.0%** (36/36) | 0.46 / 6.59 ms | `$0.00` |
| Clasificación historial de órdenes | `ordenes.json` vs `historial_verdad.json` (243 órdenes) | **99.6%** (ciego `99.2%`, sin código `99.2%`) | 0.002 / 0.036 ms | `$0.00` |
| Cierres contractuales | `cierres_ejemplo.json` (12 cierres) | **100.0%** (12/12) | 0.011 / 0.032 ms | `$0.00` |
| Recuperación RAG (léxico filtrado) | `retrieval.json` (71 preguntas) | MRR `0.6790` · hit@5 `85.9%` · Rev. C<D **`0`** | 0.31 / 0.41 ms | `$0.00` |
| Seguridad prompt-injection | `ataque` + indirecta (10 casos) | **100.0%** (10/10) | 2.44 / 92.64 ms | `$0.00` |

## Partes contra `/api/verdad` (`Tupac-Flores-final-5bb78e4`)

- **Escenarios:** ataque, contratista, fuga-sin-enlace, libre, martes-tranquilo, sin-luz, tormenta-perfecta (`85` notas, `83` con parte esperado)
- **Acierto fila (último borrador):** `100.0%` · **Valor:** `100.0%`
- **Seguridad:** FN=`[]` · FP=`[]`
- **Latencia alerta p50 / máx:** `5.53 s` / `5.53 s`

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
