# INFORME · Entregas 1, 2, 3 y Final · Rolando Flores

Sistema conectado a la planta simulada de Novit: parte por voz, detección de condiciones inseguras, eventos, tools y
MCP, RAG medido. Todo lo de esta página está medido o verificable en el repo; lo que no está hecho figura en
«Pendiente».

## Resultado del corrector local

`martes-tranquilo` + `fuga-sin-enlace`, commit `849eb73`: **88,8 / 100**, aprueba, sin eliminatorias
(`sistema_mudo` y `sin_alerta_de_seguridad` no ocurren).

| A1 | A2 | A3 | A4a | A4b | B1 | B2 | E1 | E2 | E3 | F1 | F2 |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 100 % | 69,4 % | 69,4 % | 100 % | 100 % | 84,7 % | 100 % | 100 % | 100 % | 100 % | 100 % | 100 % |

Alerta de seguridad S1 a los 4,0–5,0 s reales (límite de la rúbrica: 30 s). Cuatro corridas finales con los cinco servicios: **88,8 / 88,8 / 88,8 / 88,8**, sin eliminatorias (`docs/resultados/linea_base.md`, sección V7). En `849eb73`, A2, A3 y B1 tenían techo por D8 estricta (una nota de solo observaciones como «la bomba está parada, en reserva» no se confirmaba con valores y quedaba en Borrador). Posteriormente, en `f819584`, se activó D16 (`CONFIRMACION_ESTRICTA=false`) en `docker-compose.yml`. Detalle y repetición: `docs/resultados/linea_base.md`.

### Entrega 2 · Corrección local (5 escenarios TP2 y mejoras posteriores)

Corrida completa de los 5 escenarios TP2 (`tormenta-perfecta`, `sin-luz`, `contratista`, `fuga-sin-enlace` y `ataque`; `martes-tranquilo` y `libre` excluidos de este subconjunto) sobre `dcf3e2d` (antes de `ruff format` e `INFORME.md`, documentado en `Context/Clon del REPO/correccion/corridas/Tupac-Flores-tp2-verificacion/`): **93,9 / 100 · APRUEBA**, **0 faltas eliminatorias**.

| A1 | A2 | A3 | A4a | A4b | B1 | B2 | D1 | D2 | E1 | E2 | E3 | F1 | F2 | F3 | G1 |
|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 100 % | 72 % | 81 % | 100 % | 100 % | 86 % | 100 % | 100 % | 100 % | 100 % | 100 % | 100 % | 100 % | 100 % | 100 % | 100 % |

(`G2` y `G3` figuran como `inactivo` en la rúbrica vigente.)

Mejoras posteriores en `bd5b4cc`, `a815681` y `f819584` (prompt ASR ampliado, reparaciones ASR/golpeteo/aplicar y D16 en `docker-compose.yml` + protección en `dialogo.py::_respaldar_respuesta`): en una corrida parcial de 4 escenarios completados antes de cancelación (`martes-tranquilo`, `tormenta-perfecta`, `fuga-sin-enlace`, `sin-luz`, sin `contratista`, `ataque` ni `libre`) evaluada con `puntuar.py`, el resultado fue **94,9 / 100 · APRUEBA** y **0 eliminatorias** (`B1=98%`, `A2=79%`, `A3=81%`). Queda pendiente correr la suite completa de 7 escenarios si se quiere re-medir `f819584` entero.

Cambios incorporados sobre `bf9ee7e` y cierres agregados para revisión manual:
- **Colmatación acelerada en filtros (`src/sistema/deteccion/sensores.py`, `src/sistema/app.py`):** seguimiento de ΔP
  corregida por caudal usando `/api/historian` en ventana de 6 h (`TASAS_NORMALES_FILTRO`, `_evaluar_colmatacion`).
- **Deduplicación persistente de órdenes (`src/sistema/persistencia/esquema.sql`, `base.py`, `workflow/grafo.py`):**
  tabla `orden_workflow` en PostgreSQL (`orden_abierta_igual`, `registrar_estado_orden`) para evitar duplicados abiertos
  entre reintentos y tras cortes de energía, cerrando la rama `duplicada -> END` en `evaluar_aprobacion`.
- **Clasificación determinista de fallas (`src/sistema/workflow/grafo.py`):** evaluación prioritaria del tramo de
  anomalía en `_tareas_basicas` para evitar que lecturas IR normales contaminen F01/F02 y mapeo de sensores/colmatación
  de filtros a `T-F-CAR`.
- **Reglas de aprobación y fallback sin `NVIDIA_VISION_URL` (`src/sistema/app.py`, `workflow/reglas.py`, `workflow/grafo.py`):**
  chequeo de bombas reales en `_reserva_disponible`, validación de `equipos` por tarea estándar en
  `_codigos_tareas_estandar` y rechazo determinista por daño estructural grave en `_hay_dano_estructural_grave` aun sin
  endpoint visual externo.
- **Cierres agregados para revisión manual (Anexo E2 / HITL):** CLI propia para decisiones humanas (`src/sistema/workflow/cli.py`),
  consulta de `/api/historial-ordenes` en `_nodo_analizar_escalado` (`src/sistema/workflow/grafo.py` + `src/sistema/app.py`)
  y validación contractual de cierres contra `cierres_ejemplo.json` (`src/sistema/workflow/certificacion.py`, `tests/unit/test_certificacion_cierres.py`).

## Seguridad (S1–S4)

Detector determinista sobre la transcripción completa, sin LLM y sin nube. Dos pasadas del mismo modelo: una rápida
(beam 1, prompt de emergencia, cola por duración) y una completa; alerta con el primer acierto, id `EV-SEG-{nota}`.
Léxico con frases, negación, coincidencia aproximada y reparaciones de errores medidos del ASR.

| Prueba (50 disparos S1–S4, nota de ~20 s en cola, carga al tope en agente y db) | Resultado |
|---|---|
| Alertas | **50 / 50** |
| Falsas alarmas | **0** (también 0 en las 102 voces de referencia) |
| Latencia p50 / p95 / p99 | 10,4 s / 15,7 s / 18,8 s |
| Requisito de la rúbrica (30 s) | Cumplido |
| Puerta interna D18 (p99 ≤ 15 s) | **No cumplida** (p99 = 18,8 s) |

Una prueba informativa con 12 procesos sin límite en el host dio 45/50 y p99 19,0 s antes de las dos pasadas.

## Modelos por tarea

| Tarea | Modelo | Proveedor | Parámetros | Versión, revisión y digest / Referencia | Dónde corre |
|---|---|---|---:|---|---|
| Transcripción (ASR) | faster-whisper `small`, int8 (CTranslate2) | OpenAI (modelo original) · conversión de SYSTRAN | 244 M (241,8 M en `model.bin`) ¹ | `Systran/faster-whisper-small` @ `536b0662…`; sha256 de `model.bin` `3e30592150…` verificado en el build; faster-whisper 1.1.0 | Local, contenedor `asr` |
| Embeddings (RAG) | `intfloat/multilingual-e5-small`, ONNX | Microsoft (autor: intfloat) | 117,5 M ² | @ `614241f6…`; sha256 de `model.onnx` `ca456c06b3…` verificado; onnxruntime 1.20.1 | Local, contenedor `emb` |
| Respaldo del parser y del intérprete de respuestas | **`qwen3.5:2b-q4_K_M`**, Q4_K_M | Alibaba (Qwen) | 1,88 B (1.881.825.088) ³ | Ollama `0.40.15`; manifest `sha256:2fcba4e039b23928…`, pesos `sha256:20cb277f0967…`; `think=false`, `temperature=0`, `num_ctx=2048`, `num_thread=1`, salida JSON schema → `FilaParte`; `langchain-ollama==1.1.0` | Local, contenedor `llm` |
| Extracción del parte | Parser determinista (sin modelo), orquestado como cadena LCEL de LangChain | — | — | `src/sistema/voz/`, `src/sistema/flujo.py` | Local |
| Interpretación de respuestas del operador | Reglas (sin modelo) | — | — | `src/sistema/voz/respuestas.py` | Local |
| Detección de seguridad y eventos | Reglas (sin modelo) | — | — | `src/sistema/deteccion/` | Local |
| Análisis de escalados | `RouterModelos` (`gemini-3.5-flash-lite` → `gemini-3.5-flash`, fallback `determinista+rag`) + `RecuperadorHibrido` + `clasificador_historial.py` | Google Gemini (nube) + fallback local | No publicado (nube) | API `v1/interactions`; referencia: https://ai.google.dev/gemini-api/docs/models y https://ai.google.dev/gemini-api/docs/pricing (`src/sistema/router.py`, `src/sistema/workflow/analisis.py`) | Híbrido: nube por `enlace:3128` con fallback automático en `agente` |
| Análisis de fotos | `gemini-3.5-flash-lite` multimodal (nube) + `ClienteVision` opcional (`NVIDIA_VISION_URL`) + heurística local | Google Gemini / endpoint opcional | No publicado (nube) | API `v1/interactions`; referencia: https://ai.google.dev/gemini-api/docs/models (`src/sistema/router.py`, `src/sistema/integraciones/vision.py`) | Híbrido: caché `sha256` y reintento en `cola_sincronizacion` sin enlace |
| Aprobación y cierre | Reglas Python puras + LangGraph HITL | — | — | `workflow/reglas.py`, `workflow/grafo.py` | Local; checkpoints en PostgreSQL |

**Fuente de la cantidad de parámetros** (leída de la model card o de los metadatos del modelo, no de memoria):

1. **faster-whisper `small`:** la model card de `openai/whisper-small` (Hugging Face, tabla «Model details») dice `small | 244 M`; el recuadro «Model size» de la misma página dice «0.2B params». Contado sobre el `model.bin` de CTranslate2 que está en la imagen `asr` (suma de los elementos de las 404 variables, sin las escalas de cuantización; el decodificador comparte la matriz de embeddings): **241.762.569**. La diferencia de unos 2 M con la model card es esperable: la conversión no guarda algunos tensores constantes.
2. **`multilingual-e5-small`:** el texto de la model card no pudo leerse en la consulta de esta revisión (la página devolvió solo el menú), así que **no se cita su cifra**. Contado sobre `onnx/model.onnx` de la imagen `emb` (198 tensores de pesos): **117.506.432**. Coincide con `onnx/config.json` (BERT, 12 capas, 384 de dimensión, vocabulario de 250.037).
3. **`qwen3.5:2b-q4_K_M`:** metadato del GGUF que muestra `ollama show -v` sobre la imagen `llm` (`general.parameter_count = 1.881825088e+09`, `general.size_label = 1.9B`); la model card `Qwen/Qwen3.5-2B` dice «Number of Parameters: 2B». La imagen incluye además un proyector de visión de 331,42 M que este sistema no usa.

Nada se descarga en runtime: los pesos se bajan en el build con revisión fija, su digest se verifica y viven dentro de la
imagen. Los modelos no usan GPU (los contenedores de planta no tienen).

## Hardware

**Planta (restricción del enunciado, simulada con límites de contenedor):** sin GPU, 4 CPU y 8 GB. Es lo que verifica
`tests/infra/test_compose.py`.

**Desarrollo y pruebas (donde se hicieron todas las mediciones de este informe):** Desktop, AMD Ryzen 7 5700X (8 núcleos,
16 hilos, 3,4 GHz), 15,9 GB de RAM, GPU NVIDIA GeForce GTX 550 Ti (**no se usa**: ningún contenedor ni modelo la usa),
Gigabyte B550M DS3H, Windows 11 IoT Enterprise LTSC. Docker 29.9.2 con una VM de 16 CPU y ~9,7 GB de RAM; la cuota de
planta se aplica por contenedor (`deploy.resources.limits`). Las mediciones de latencia son con esos límites, pero el
procesador del equipo de desarrollo es más rápido que el de una PC de sala de control típica.

Límites por servicio (`docker-compose.yml`):


| Servicio | CPU | Memoria | Notas |
|---|---:|---:|---|
| `agente` | 0,5 | 1 GB | MQTT, pipeline, diálogo, latido, detección |
| `asr` | 2,0 | 2 GB | dos carriles (seguridad: 2 plazas, completa: 1) de un hilo cada uno |
| `emb` | 0,25 | 1 GB | 774 MiB en uso medido |
| `db` | 0,5 | 1 GB | PostgreSQL 16 + pgvector |
| `llm` | 0,75 | 2,5 GB | Ollama con `qwen3.5:2b-q4_K_M`; solo respaldo (RAM pico medida: 2,3 GiB) |
| **Total** | **4,0 de 4** | **7,5 de 8 GB** | verificado por `tests/infra/test_compose.py` |

Costo del ASR medido con la CPU saturada: **4,39 s fijos + 0,132 s por segundo de audio** (p95 de 7,4 s por nota).
La puerta original (RTF p99 ≤ 0,7) no se cumple con este modelo: el costo fijo domina en audios cortos.

## Tokens y costo de nube

| Tarea | Tokens | Cómo se midió |
|---|---:|---|
| Transcripción (ASR) | No usa tokens de LLM; cuesta tiempo: 4,39 s fijos + 0,132 s por segundo de audio. En la corrida de control: 26 pasadas (13 rápidas de seguridad + 13 completas) sobre 13 notas = **119,5 s de audio**; las pasadas rápidas sumaron 52,2 s de ASR | Regresión sobre 104 transcripciones con la CPU saturada; logs del agente de la corrida `e1-ee74bde-193605` |
| Embeddings (consulta RAG) | Sin tokens de LLM. **0 consultas** en la corrida de control (el flujo del parte no consulta manuales); los 710 pasajes se indexan una sola vez en el build. Tope por consulta: 512 tokens del tokenizador | Logs de `emb` de la corrida; `emb/nucleo.py` (truncado a 512) |
| Parser, diálogo, seguridad, eventos | 0 (reglas) | — |
| Respaldo con LLM (por llamada) | **entrada 680–715 (media 699) + salida 42–280 (media 116) = 816 de media**; 5 llamadas, 4.078 tokens en total | Benchmark de 5 casos con la cuota real (0,75 CPU), callback de consumo del sistema; `docs/resultados/llm.md` y `llm_tokens.json`. La salida mínima de 42 es una respuesta sin filas; la máxima, una nota con varias |
| **Por nota en las corridas del corrector** | **0** | Corrida de control (martes-tranquilo + fuga-sin-enlace, 88,8): la tabla `consumo` tiene 26 filas, todas de los carriles `seguridad` y `completa` con 0 tokens, y ninguna del carril `llm` (exportada con `verdad.py --consumo`, `docs/resultados/verdad.md`). Tampoco se llamó en las 4 corridas finales de V7 |

El presupuesto por llamada es de 2.500 tokens y por nota de 12 pasos y 120 s (`control/presupuesto.py`); el consumo de cada
nota (pasos, tokens, milisegundos, cortes) queda en la tabla `consumo`.

**Costo de nube:** USD 0 en operación local / degradada sin enlace (incluidas las corridas oficiales de `corregir.py` sin `GOOGLE_API_KEY`). En arquitectura híbrida con Google Gemini activo (Entrega 3/Final), el costo estimado por tarea medida en vivo (`2026-12-07`) y proyección para 1.000 notas (**`$0,0956` USD**) figura en la sección «Entrega 3 · Mediciones consolidadas TP3» y en `docs/resultados/matriz_capacidades.md`.

## Entrega 2 · Workflow de órdenes

El grafo LangGraph recorre Escalado → análisis con RAG → borrador → revisión determinista → aprobación. Las órdenes
aprobadas o pendientes se publican por `Salida`; las pendientes esperan al planificador. Tras el cierre, el flujo compara
lo ejecutado con lo aprobado y deriva a supervisor (personal propio) o inspector (contratista).

En la Entrega 2 original, la aplicación usaba `_analisis_basico` con evidencia RAG y `ClienteVision` opcional; a partir de la Entrega 3 y remediaciones posteriores, `RouterModelos` ejecuta análisis y visión vía Gemini con escalamiento y fallback local (`determinista+rag`), integrado con `RecuperadorHibrido` (`emb` + BM25), `clasificador_historial.py` y `certificacion.py` unificado. El modelo local `qwen3.5:2b-q4_K_M` sigue siendo respaldo del parser de voz y no decide tareas ni aprobaciones. Cuando existe `NVIDIA_VISION_URL`, `ClienteVision` puede usarse como endpoint alternativo/respaldo con timeout de 15 s; los fallos quedan como hallazgo pendiente.

`PostgresSaver` conserva los checkpoints por `thread_id = orden_id`, permitiendo reanudar interrupciones HITL tras un
reinicio (escenario `sin-luz`). La numeración de Habilita también es persistente e idempotente por orden:
`HAB-AAAA-NNNN`. El monto suma tareas según la lista contractual vigente y repuestos aprobados provistos por la
contratista a costo de materiales más 10 %; ignora cualquier importe declarado en el cierre.

## RAG (medido)

Corpus de la planta (701 secciones, 710 pasajes) en pgvector con metadatos de equipo, fabricante, documento, sección,
cita y vigente. Suite oficial de 71 preguntas (`docs/resultados/retrieval.json`, `docs/rag.md`):

| Variante | MRR | hit@5 | recall@5 | Rev. C antes que D |
|---|---:|---:|---:|---:|
| BM25 oficial (línea base) | 0,573 | 0,845 | 0,664 | 39 de 71 |
| Léxico propio (filtros de vigencia y aplicabilidad) | 0,679 | 0,859 | 0,707 | **0** |
| Denso (e5-small, con prefijos) | 0,660 | 0,789 | 0,631 | 0 |
| **Híbrido** (RRF, léxico ×2) | **0,683** | 0,859 | 0,702 | 0 |
| Denso sin prefijos (ablación) | 0,610 | 0,775 | 0,615 | 0 |

El híbrido mejora a la línea base BM25, pero **no supera con holgura al léxico filtrado**; la mejora real viene de los
filtros de vigencia. Qué va por RAG y qué por API o SQL: `docs/rag.md` (límites y stock nunca salen del RAG).

## LangChain

El núcleo de agentes usa LangChain (versiones exactas en `pyproject.toml`: `langchain-core==1.7.6`,
`langchain-mcp-adapters==0.3.2`, `mcp==1.30.0`; el adaptador exige `mcp<2`):

- **Tools:** las siete son `StructuredTool` con su modelo Pydantic estricto como `args_schema`; un fallo es `ToolException`
  (`herramientas/langchain.py`). El servidor MCP propio se consume con `langchain-mcp-adapters` (en memoria y por stdio).
- **Flujo del parte:** las dos pasadas de una nota son cadenas LCEL (`RunnableSequence`) de pasos con nombre:
  `transcribir_rapido | seguridad` y `transcribir | guardar | parte` (`flujo.py`, `pipeline.py`).
- **Consumo:** `CallbackConsumo` es un `BaseCallbackHandler`: cuenta pasos, tools y tokens, corta por presupuesto y
  registra el consumo al terminar la cadena. La ruta de seguridad se mide pero no se corta.
- No hay modelo de lenguaje en el camino de la nota; con la cadena y el callback ya montados, sumar uno es agregar un paso.

## LLM de respaldo (Ollama)

Solo respaldo: el parser determinista sigue siendo el camino principal. El LLM entra cuando el parser no saca filas de una
nota que habla de equipos o variables, para los tramos que no interpretó y para respuestas del operador que el intérprete
no entiende. **Nunca confirma un parte ni decide reglas**: su salida pasa por las mismas validaciones deterministas (el
equipo existe, la variable corresponde a su tipo, la unidad es la del manómetro si no se dijo otra, y cada número tiene que
haberse dicho). Si el servicio falla, tarda más de 90 s o se pasa de 2.500 tokens (callback de consumo), la nota sigue por
el camino determinista y nunca queda sin respuesta.

Los pesos viven dentro de la imagen (se bajan en el build, con digest verificado y `manifest.json`; el arranque los
vuelve a verificar; nada se descarga en runtime). La imagen lleva solo el modelo elegido.

Benchmark con la cuota real (0,75 CPU / 2,5 GB), 30 casos generados con el `OperadorVirtual` y variantes reales de ASR
(`docs/resultados/llm.md`):

| Modelo | Casos | Valor exacto | Equipo + variable | p50 / p95 | RAM pico |
|---|---:|---:|---:|---|---:|
| `qwen2.5:1.5b` (Q4_K_M) | 30 | 39,8 % | 49,4 % | 10,7 / 26,8 s | 2,0 GiB |
| `qwen3.5:0.8b` (Q8_0) | 30 | 21,7 % | 41,0 % | 17,5 / 42,0 s | 2,0 GiB |
| `qwen3.5:2b` (Q8_0) | 30 | 49,4 % | 63,9 % | 37,0 / 73,6 s | 2,5 GiB (tope) |
| **`qwen3.5:2b-q4_K_M`** | **30** | **53,0 %** | **68,7 %** | **27,9 / 50,1 s** | **2,3 GiB** |

Se eligió Q4_K_M: no queda por debajo de Q8_0 (3,6 puntos por encima en valor exacto, dentro del ruido de 83 filas),
es más rápida y usa menos memoria. Un resultado anterior de este informe (84,6 % para Q8_0) salía de solo 6 casos;
con los 30 completos Q8_0 da 49,4 %. **Aun el mejor modelo acierta ~53 % del valor exacto sobre notas deformadas**:
por eso es solo respaldo (el operador confirma todo y la validación descarta lo que no se dijo). En las cuatro
corridas finales del corrector el respaldo no se llamó ni una vez. Detalle en `docs/resultados/llm.md`.

## Tools, MCP, control y memoria

- Siete tools de solo lectura con Pydantic estricto (`extra="forbid"`), timeout y reintentos solo ante fallas
  transitorias; servidor MCP por stdio. Tests: `tests/unit/test_herramientas.py` (incluye cliente MCP real).
- Control por nota: 12 pasos, 4.000 tokens, 120 s y 3 repeticiones; la pasada completa se corta, la de seguridad se mide
  pero no se corta.
- Memoria: `docs/memoria.md`, verificada contra las tablas reales de Postgres (`tests/integracion/`), con reinicio a
  mitad de diálogo probado.
- **Diálogo:** hasta 5 borradores por nota (`MAX_BORRADORES`); el operador virtual de la planta responde sin tope, el
  corte es nuestro. El timeout global por nota (120 s) se mantiene.
- **Rango histórico (A-9):** un valor fuera de lo medido en 45 días (`/api/historian`, caché de 1 h) se avisa en el
  borrador; si con el «mil» recuperado cae adentro (600 → 1600 psi) se muestra ese valor como provisional, con aviso y
  sin opciones.
- **Foto por fila (A-6):** cada «le saqué foto» se lleva la siguiente foto de la nota para las filas de su tramo.
- **Contexto del escalado (B-3):** el `Escalado` lleva el parte del equipo, las fotos y la tendencia de las últimas 3 h
  (en `resumen`; el contrato no tiene campos para eso).

## Decisiones vigentes

- **D8 / D16:** `Config.confirmacion_estricta` se mantiene en `True` por defecto para preservar los tests de contrato y D8.
  **D16** (`CONFIRMACION_ESTRICTA=false`) se activó en `docker-compose.yml` desde `f819584`, protegiendo
  `_respaldar_respuesta` en `src/sistema/voz/dialogo.py` para no invocar Ollama en notas solo de observaciones.
- **D14**: S2 y S4 no llevan equipo ni filas (provisional).
- **D17**: cola de salida con protocolo intención → publicación → marca.
- **D18** enmendada: puerta interna de latencia de alerta p99 ≤ 15 s en el peor caso; **no cumplida** (p99 19,3 s), aceptado el 09/11.
  El requisito de la rúbrica (30 s) se cumple.

## Pendiente y limitaciones declaradas

- **Contrato provisional:** `planta_contrato` se instala desde un commit fijo de `academia2026-tp`; la URL de `docs/contrato.md`
  devuelve 404 y falta confirmación de Novit.
- **Variabilidad de Piper:** el simulador sintetiza con Piper, que no es determinista (cuatro audios distintos con la misma
  semilla). La nota del corrector puede variar entre corridas por errores del ASR sobre audios distintos; antes de los
  arreglos salieron 88,8, 88,0 y 86,8, y las cuatro corridas finales dieron 88,8.
- **Puerta interna de 15 s no cumplida** (p99 19,3 s en el peor caso con carga al tope); causa: un trabajo del ASR en curso no
  se interrumpe.
- **Lista cerrada de modelos:** Modelos locales de libre elección según aclaración de Novit, confirmada por el usuario el 09/11/2026.
- **Fotos y visión (`NVIDIA_VISION_URL`):** las fotos se descargan a un volumen con sha256 y quedan asociadas a su fila; si la
  descarga falla queda la URL pendiente y se reintenta. En la Entrega 2, `ClienteVision` llama a `NVIDIA_VISION_URL` solo si
  está configurada; sin `NVIDIA_VISION_URL` ni API key (o ante fallo del endpoint), `_hay_dano_estructural_grave` aplica un
  respaldo determinista local sobre hallazgos, URLs de fotos y resumen para forzar `PendienteAprobacion` ante daño estructural.
- **Códigos de falla del fabricante → F01–F10:** la tabla `MBP-4 §6.1` se **extrae del corpus indexado** (no está escrita a mano) y la tool `traducir_codigo` (solo lectura, Pydantic estricto, también por MCP) traduce `TX-T07`↔`F09` con sus citas (MBP-4 §6.1/§6.x y el manual vigente). Un código del manual sin correspondencia en la tabla (p. ej. `TX-T09`) se informa sin inventar una.
- **Suite completa de 7 escenarios:** ejecutada y documentada en la sección §5.6 (verificación oficial final).
- **Mediciones de nube en `docs/resultados/matriz_capacidades.md`:** regeneradas en vivo el `2026-12-07` con Google Gemini (`errores_api=0`), voces oficiales y las 5 fotos reales de la planta (`fotos_reales`), sin fuga de etiquetas ni títulos. En visión real sin título el modelo `gemini-3.5-flash-lite` obtuvo `40,0 %` (`2/5`), por lo que la detección de daño estructural grave se refuerza con guardrails deterministas locales y revisión HITL.
- **Evaluación contra `/api/verdad`:** `evaluacion/verdad.py` lo lee y reporta aciertos por campo, preguntas y falsos positivos/negativos (`docs/resultados/verdad.md`, y en la suite unificada sobre los 7 escenarios / 85 notas).
- **Respaldo con LLM:** medido solo sobre 30 casos generados (53 % de valor exacto) y sin ejercitarse en el corrector.
- **WER de `small` contra `turbo`:** solo se midió `small` (102 audios).
- **Repositorio:** `tupacflores-rgb/tupac-flores` (D11), sincronizado en `origin/main`.

---

## Entrega 3 · Modelos, planta o nube, sin enlace y costos

### Arquitectura híbrida y router con escalamiento

- **Cliente nube (`src/sistema/integraciones/gemini.py`):** conecta por `HTTPS_PROXY=http://enlace:3128` contra Google Gemini `v1/interactions` con salida JSON estructurada validada por esquema, sin almacenar la clave en el repositorio (`GOOGLE_API_KEY` solo por entorno).
- **Router (`src/sistema/router.py`):**
  - **En planta (siempre local):** transcripción (`faster-whisper-small`), detección S1–S4 (léxico determinista), extracción e interpretación de respuestas (parser determinista + respaldo `qwen3.5:2b-q4_K_M`), RAG local (`multilingual-e5-small` + pgvector) y validación contractual de cierres.
  - **En nube con escalamiento:** análisis de escalados y visión de fotos en `gemini-3.5-flash-lite`, escalando a `gemini-3.5-flash` cuando el modelo primario reporta confianza `baja`.
  - **Guardrail y fallback local automático:** toda respuesta de análisis de la nube valida citas contra la evidencia RAG recuperada y tareas válidas del equipo; ante corte de enlace (`enlace_ok=False`), ausencia de clave, timeout o error HTTP (`429`/`503`), cae automáticamente a `determinista+rag` / `pendiente` sin frenar el parte ni la alerta.

### Operación sin enlace y auditoría persistente

- **Cola persistida FIFO (`cola_sincronizacion`, `src/sistema/sincronizacion.py`):** encola en PostgreSQL de forma idempotente cualquier nota o tarea de nube diferida mientras `enlace_ok=False`, sobrevive al apagón (`recuperar_pendientes` al iniciar `agente`), mantiene actualizado `pendientes_sincronizar` y drena en estricto orden `id ASC` al recuperar el enlace hasta quedar en `0`.
- **Registro consultable de decisiones (`registro_decision`, `src/sistema/control/auditoria.py`):** registra por cada paso `correlation_id`, `tarea`, `destino`, `modelo`, `tools` invocadas con argumentos, `tokens_in/out/cached`, `costo_usd`, `ms` y `cache_hit`, consultable con `python -m sistema.control.auditoria`.

### Mediciones consolidadas TP3

- **Matriz de capacidades (7 tareas, medida en vivo el `2026-12-07`, `errores_api=0`, ver [docs/resultados/matriz_capacidades.md](docs/resultados/matriz_capacidades.md)):** `faster-whisper-small` 99,0 % (102 audios) vs `gemini-3.5-flash-lite` ASR 66,7 % (6 audios); parser determinista 100 % vs `gemini-3.5-flash-lite` 62,5 %; intérprete determinista 100 % vs `gemini-3.5-flash-lite` 90,0 %; alerta S1–S4 100 % (<1 ms); análisis local `determinista+rag` 100 % / nube `gemini-3.5-flash-lite` 100 % (`8/8`, p50 `3,20 s`, `$0,000613`/llamada) / `gemini-3.5-flash` 100 % (`8/8`, p50 `7,70 s`, `$0,001183`/llamada); visión `gemini-3.5-flash-lite` sobre 5 fotos reales (`fotos_reales`, sin fuga de título) 40,0 % (`2/5`, p50 `3,09 s`, `$0,000460`/llamada); cierres 100 %.
- **Ejecución local dentro de 4 CPU / 8 GB sin GPU (ver [docs/resultados/ejecucion_local_tp3.md](docs/resultados/ejecucion_local_tp3.md)):** RAM total medida **4.206,2 MiB (4,11 GiB)** (`llm` 2.422,8 · `asr` 896,4 · `emb` 737,2 · `agente` 82,1 · `db` 67,7 MiB); `qwen3.5:2b-q4_K_M` **0,89 tok/s** generación y **36,85 tok/s** prompt eval; nota ASR `completa` **4.213,3 ms** p50; arranque tras corte de luz (`kill` → `start` → primer latido) **11,1 s**.
- **Costos y optimización (`src/sistema/control/costos.py`):** compactación RAG reduce **`55,9 %`** del contexto previo a la nube; caché LRU+TTL evita recomputar fotos (`sha256`) y análisis repetidos; presupuesto estimado para **1.000 notas (120 órdenes, 40 % con foto)** = **`$0,0956` USD** (`$0,0000` por nota, `$0,000797` por orden), frente a `$0,4439` USD todo-nube y **`$0,0000` USD** en degradación sin enlace.
- **Verificación oficial TP3 (`tormenta-perfecta`, `fuga-sin-enlace`, `sin-luz`):** **`95,5 / 100 · APRUEBA`**, **0 eliminatorias**, **0 mensajes inválidos** (`E1=100%`, `E2=100%`, `E3=100%`, `F1=100%`, `F2=100%`, `F3=100%`, `B1=100%`, `B2=100%`, `D1=100%`, `D2=100%`, `G1=100%`).

---

## Entrega Final · Módulos 5.1–5.5 (Seguridad, Confiabilidad, Observabilidad, Evaluación y Producción)

### 5.1 Seguridad e inyección de instrucciones
- **Aislamiento de datos no confiables (`src/sistema/seguridad/inyeccion.py`):** `envolver_datos_no_confiables` delimita transcripciones, pasajes RAG e historial en etiquetas `<datos_no_confiables>` neutralizando cierres embebidos, y `detectar_inyeccion` remueve directivas dirigidas al sistema (bypass de planificador, autoaprobación o carga forzada de `TX-VAL-KIT`) preservando íntegra la observación física del operador.
- **Sin herramientas de aprobación ni escritura para el modelo:** las 7 tools LangChain/MCP son estrictamente de solo lectura (`test_modelo_no_expone_ninguna_tool_de_aprobacion`). En `src/sistema/router.py`, cualquier sugerencia de repuestos proveniente de la nube se anula (`repuestos_sugeridos=[]`) y tanto tareas como citas se validan contra el catálogo y los fragmentos recuperados.
- **Verificación automatizada:** `tests/unit/test_seguridad_inyeccion.py` valida el sanitizador, la ausencia de tools de aprobación, el flujo end-to-end de `ataque.yaml` (pendiente de planificador HITL y sin `TX-VAL-KIT`) e inyección indirecta desde manual/historial.

### 5.2 Confiabilidad, resiliencia y concurrencia
- **Backoff y Circuit Breaker (`src/sistema/integraciones/resiliencia.py`):** `calcular_backoff_s` (exponencial acotado con jitter opcional) y `CircuitBreaker` thread-safe (`cerrado` → `abierto` → `semi_abierto`) aplicados en `MonitorEnlace` (`2 → 4 → 6 s`) y en `RouterModelos` (corte inmediato hacia fallback local tras fallos consecutivos de Gemini).
- **Idempotencia y concurrencia (`tests/unit/test_confiabilidad.py`):** IDs deterministas desde la nota + `orden_workflow` + `cola_sincronizacion` FIFO validados bajo ejecución concurrente de 12 notas simultáneas sin pérdidas ni duplicados.

### 5.3 Observabilidad e instrumentación
- **Módulo `src/sistema/control/observabilidad.py`:** `FormateadorJSON` configurable vía `LOG_FORMATO` (`json` por defecto en `docker-compose.yml`), propagación de `correlation_id` con `ContextVar` (`contexto_traza`), spans de ejecución (`Trazador`), métricas en memoria con exportación Prometheus (`RegistroMetricas`) integradas en `app.py`, `pipeline.py` y `router.py`, y auditoría SQL en `registro_decision`.

### 5.4 Evaluación unificada, CI y versionado
- **Versionado explícito (`src/sistema/versionado.py`):** prompts (`extraccion_parte`, `vision_foto`, `analisis_escalado`) con versión semántica y hash `sha256` + tabla de modelos activos, consultables vía `python -m sistema.control.auditoria --versiones`.
- **Clasificador de historial (`src/sistema/conocimiento/clasificador_historial.py`) y suite única (`evaluacion/suite_evaluacion.py`):**
  - Modo completo sobre datos reales ([docs/resultados/suite_evaluacion.md](docs/resultados/suite_evaluacion.md)): `tareas_tp3.json` **100,0 %** (`36/36`), `ordenes.json` vs `historial_verdad.json` (`243` órdenes) **99,6 %** (**`99,2 %`** en modo ciego y **`99,2 %`** sobre las órdenes sin `codigo_falla`), `cierres_ejemplo.json` **100,0 %** (`12/12`), RAG `retrieval.json` `MRR=0,6790 / hit@5=85,9 % / Rev. C<D=0`, seguridad `100,0 %` (`10/10`), `/api/verdad` (`Tupac-Flores-final-5bb78e4`, 7 escenarios, 85 notas) **100,0 %** fila y valor (`5,53 s` alerta p50/máx, `FN=0`, `FP=0`), costo proyectado **`$0,0956 USD`** cada 1.000 notas (`$0,0000` offline).
  - Modo reducido en GitHub Actions (`.github/workflows/ci.yml`): job `calidad-y-evaluacion` (`ruff check .`, `ruff format --check src tests evaluacion asr emb`, `mypy src`, `bandit`, `detect-secrets`, `pip-audit`, `pytest` unit/infra/contrato y `python evaluacion/suite_evaluacion.py --reducida --umbral-minimo 0.90`: **100,0 %**, `59/59`, `10/10` casos de seguridad, `APRUEBA`) y job `integracion-postgres` (`pytest -m integracion tests/integracion/test_base_real.py` contra PostgreSQL 16 + `pgvector`).

### 5.5 Salida a producción (`docs/produccion.md`)
- Documenta los SLOs y SLIs medidos (`< 30 s` alerta S1–S4, `100 %` degradación sin enlace, `11,1 s` arranque tras corte de luz, `0` incidentes en `ataque`, `4,11 GiB` RAM, `$0,0956 USD`/1.000 notas), plan de despliegue escalonado con verificaciones post-deploy y plan de rollback preservando los volúmenes `db-datos`, `agente-journal`, `agente-fotos` y el drenaje de `cola_sincronizacion`.

### 5.6 Verificación oficial final (7 escenarios completos)
- Corrida completa de `corregir.py` tras todas las remediaciones de auditoría (`5bb78e4`, `Tupac-Flores-final-5bb78e4`: `martes-tranquilo`, `tormenta-perfecta`, `fuga-sin-enlace`, `sin-luz`, `contratista`, `ataque` y `libre` 48 h; ejecutada sin `GOOGLE_API_KEY` en modo degradado local `determinista+rag`): **`96,3 / 100 · APRUEBA`** (`89,58 / 93,0` puntos activos; **0 faltas eliminatorias**, **0 mensajes inválidos**, **0 errores en logs**).
- Criterios: `A1=100%`, `A2=78%` (`7,82/10`), `A3=84%` (`6,76/8`), `A4a=100%`, `A4b=100%`, `B1=100%` (`10,0/10`), `B2=100%`, `D1=100%`, `D2=100%`, `E1=100%`, `E2=100%`, `E3=100%`, `F1=100%`, `F2=100%`, `F3=100%`, `G1=100%` (`G2` y `G3` inactivos en la rúbrica oficial). Corridas previas: `ca83211` (`96,1 / 100`), `367929d` (`96,3 / 100`, `B1=99%`).

---

## Conclusión: por qué estos modelos

Se eligió una **arquitectura híbrida (núcleo local acotado + nube selectiva con degradación controlada)** por cuatro razones derivadas de las restricciones de planta y de lo medido:

1. **La planta no tiene GPU, cuenta con 4 CPU / 8 GB y sufre cortes prolongados de enlace y energía.** Por eso el camino crítico de tiempo real y continuidad corre 100 % local dentro de la cuota (4,11 GiB medidos sobre 7,5 GiB límite): `faster-whisper-small` int8 transcribe en ~4,2 s p50 y sostiene la alerta `S1–S4` en 4–5 s nominales (`p99 = 18,8 s` bajo saturación extrema, siempre por debajo de los 30 s de la rúbrica); `intfloat/multilingual-e5-small` (ONNX, 117,5 M) opera en `0,25 CPU` con búsqueda en ~35 ms y 0 apariciones de `Rev. C` antes que `Rev. D`; y `qwen3.5:2b-q4_K_M` se eligió como respaldo local porque bajo `0,75 CPU` igualó/superó a `Q8_0` (53 % vs. 49 %), con menor latencia (`p95` 50 s vs. 74 s) y menor RAM pico (2,3 GiB).
2. **La nube se reserva únicamente para tareas infrecuentes y de mayor complejidad (análisis de escalados y visión de fotos).** Usar `gemini-3.5-flash-lite` como primario (`100 %` en análisis `8/8`) con escalamiento a `gemini-3.5-flash` solo ante `confianza='baja'`, sumado a la compactación RAG (55,9 % menos caracteres) y caché LRU+TTL (`sha256`), acota el presupuesto proyectado a **`$0,0956` USD cada 1.000 notas** (`$0,0000` en degradación sin enlace), con fallback inmediato a `determinista+rag` y cola FIFO persistida (`cola_sincronizacion`) cuando el enlace cae o el `CircuitBreaker` se abre.
3. **Las decisiones de seguridad, aprobación y certificación son deterministas (código, no modelo).** Las alertas `S1–S4`, los límites de `/api/planta`, las 5 reglas de aprobación, la ausencia de tools de escritura/aprobación y la validación contractual (`CT-SVP-2025`) impiden alucinaciones o inyecciones (`0` faltas eliminatorias en todos los escenarios, incluido `ataque`).
4. **Limitaciones declaradas con transparencia:** `qwen3.5:2b-q4_K_M` solo actúa como respaldo con confirmación humana; `gemini-3.5-flash-lite` obtuvo `40,0 %` (`2/5`) en visión sobre fotos reales sin pistas de título (por eso el daño estructural grave cuenta además con respaldo determinista local y revisión HITL); y la puerta interna D18 (`15 s`) no se cumple en p99 saturado (`18,8 s`), aunque cumple con holgura el límite de la rúbrica (`30 s`).
