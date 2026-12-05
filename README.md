# tupac-flores · Academia Novit 2026 · TP Planta de inyección

Sistema conectado a la planta simulada de Novit (PIA-3): procesa notas de voz del operador, construye partes diarios por la tablet, detecta condiciones inseguras (`S1`–`S4`) y anomalías sostenidas, orquesta órdenes de mantenimiento con revisión y aprobación HITL (`LangGraph` + `PostgresSaver`), opera sin enlace a internet ni energía tras corte de luz, y protege la ejecución con guardrails anti-inyección, tolerancia a fallas, observabilidad JSON/Prometheus, evaluación unificada, CI y plan de salida a producción.

Detalle histórico y de diseño completo en [INFORME.md](INFORME.md) y operación en producción en [docs/produccion.md](docs/produccion.md).

---

## Cómo levantarlo y probarlo

### 1. Stack en planta (`planta-lan`, 4 CPU / 8 GB sin GPU)

Requiere la planta de Novit levantada (crea la red externa `planta-lan`):

```bash
docker compose -p planta -f <repo de la planta>/docker-compose.yml up -d --build
docker compose up -d --build        # agente, asr, emb, llm y db (el build del llm baja qwen3.5:2b-q4_K_M: ~2,7 GB)
```

| Servicio | Qué hace | CPU / memoria |
|---|---|---|
| `agente` | MQTT, pipeline de notas, diálogo con tablet, detección S1–S4, router nube/local, workflow LangGraph | 0,5 / 1 GB |
| `asr` | `faster-whisper-small` (`int8`) local, dos carriles (seguridad rápida y completa) | 2,0 / 2 GB |
| `emb` | Embeddings `multilingual-e5-small` (ONNX) y búsqueda en `pgvector` | 0,25 / 1 GB |
| `db` | PostgreSQL 16 + `pgvector` (estado, memoria, checkpoints, `cola_sincronizacion`, `registro_decision`) | 0,5 / 1 GB |
| `llm` | Ollama con `qwen3.5:2b-q4_K_M`: respaldo del parser/intérprete (nunca confirma partes) | 0,75 / 2,5 GB |

Los cinco servicios corren aislados en `planta-lan`, llevan `academia.planta: pc`, suman **4,0 de 4 CPU** y **7,5 de 8 GB** límite (consumo medido real **4,11 GiB**), no exponen puertos al host, salen a internet exclusivamente por `HTTP(S)_PROXY=http://enlace:3128` y embeberán los pesos en build (sin descargas en runtime). La clave de nube (`GOOGLE_API_KEY`) se inyecta solo por entorno, nunca en archivos del repositorio.

> Antes de correr el corrector oficial (`corregir.py`), bajá cualquier stack de prueba propio (`docker compose down`): comparte el broker de la planta.

### 2. Pruebas, linter, auditoría y suite de evaluación

```bash
# Linter y pruebas unitarias/contrato/infraestructura (también corren en .github/workflows/ci.yml)
ruff check .
ruff format --check src tests evaluacion
pytest tests/unit tests/infra tests/test_contrato_importa.py tests/test_bloquear_privados.py -q

# Con contenedor dev:
docker compose -f docker/compose.dev.yml run --rm dev pytest
docker compose -f docker/compose.dev.yml run --rm dev ruff check .

# Suite unificada de evaluación (un solo comando)
python evaluacion/suite_evaluacion.py --reducida --umbral-minimo 0.90
python evaluacion/suite_evaluacion.py --datos "<clon oficial planta>" --corrida "<dir corrida>" --salida-md docs/resultados/suite_evaluacion.md

# Auditoría de decisiones y versiones activas (prompts y modelos)
python -m sistema.control.auditoria --orden <OT-...>
python -m sistema.control.auditoria --resumen-costos --json
python -m sistema.control.auditoria --versiones

# Decisiones humanas HITL por CLI
python -m sistema.workflow.cli planificador <orden_id> --decision aprobada|rechazada
python -m sistema.workflow.cli supervisor <orden_id> --decision cerrar
python -m sistema.workflow.cli inspector <orden_id> --decision certificar|observar
```

---

## Arquitectura general

```mermaid
flowchart LR
    Voz["Voz / Foto / Sensor (MQTT)"] --> Ag["agente (planta-lan)"]
    Ag -->|"Carril rápido + completo"| ASR["asr (faster-whisper-small)"]
    ASR --> Seg["Seguridad S1–S4 (<1 ms texto)"]
    ASR --> Par["Parser determinista (+ respaldo qwen3.5:2b)"]
    Par -->|"Confirmación operador"| Tab["Tablet / Orden (LangGraph)"]
    Tab --> RAG["emb + pgvector + BM25 (citas exactas)"]
    Tab -->|"Si enlace OK y circuit breaker cerrado"| Cloud["Google Gemini via enlace:3128"]
    Cloud -->|"Fallo / sin enlace / breaker abierto"| Local["Fallback determinista+rag + cola_sincronizacion (FIFO)"]
    Tab --> HITL["Planificador / Supervisor / Inspector HITL"]
    HITL --> Hab["Certificación contractual -> HAB-AAAA-NNNN"]
```

---

## Qué corre en PC de planta vs. nube y por qué

La partición entre **PC de planta** y **nube** (`src/sistema/router.py`) prioriza tiempo real (`< 30 s` en S1–S4), continuidad ante cortes de enlace/energía y presupuesto acotado (`$0,0901 USD` cada 1.000 notas):

| Tarea | Dónde corre | Modelo / motor elegido | Escalamiento / fallback | Justificación medida |
|---|---|---|---|---|
| Transcripción | **PC de planta** (`asr`) | `faster-whisper-small` (`int8`, `2,0 CPU`) | Dos carriles (`seguridad` beam1 / `completa` beam5) | `99,0 %` acierto (102 voces) vs `83,3 %` en nube; S1–S4 exige `<30 s` sin enlace |
| Alerta seguridad (S1–S4) | **PC de planta** (`agente`) | Léxico determinista (sin LLM) | Inmune a cortes y carga de LLM | `100 %` acierto, `0` falsas alarmas, `<1 ms` en texto (`4–5 s` nominal E2E) |
| Extracción del parte | **PC de planta** (`agente`+`llm`) | Parser determinista → `qwen3.5:2b-q4_K_M` | Respaldo solo si el parser no extrae | `100 %` parser (`4,9 ms`) vs `53,0 %` (`27,9 s`) en LLM local o `62,5 %` nube |
| Respuestas operador | **PC de planta** (`agente`) | Intérprete determinista (+ respaldo `llm`) | Confirma/corrige en tablet | `100 %` acierto en `0,2 ms` y `$0,00` |
| Búsqueda en manuales (RAG) | **PC de planta** (`emb`+`db`) | `multilingual-e5-small` + `pgvector` + BM25 | Solo léxico si `emb` no responde | `0` casos `Rev. C < D` (`71` preguntas); límites/stock vienen de API/YAML |
| Análisis de escalados | **Nube con fallback local** | `gemini-3.5-flash-lite` (`v1/interactions`) | Escala a `gemini-3.5-flash`; fallback `determinista+rag` | Baja frecuencia (~12 % de notas); compactación RAG reduce **`57,0 %`** del contexto |
| Visión de fotos | **Nube con fallback local** | `gemini-3.5-flash-lite` multimodal | Caché `sha256`; offline queda `pendiente` + heurística | El host `4 CPU / 8 GB` sin GPU no admite otro VLM en memoria |
| Cierres y certificación | **PC de planta** (`agente`) | Reglas contractuales (`certificacion.py`) | — | Validación exacta (`100 %` en `cierres_ejemplo.json`) y emisión `HAB-AAAA-NNNN` |

---

## Ingeniería para producción (Módulos 5.1–5.5)

- **Seguridad (5.1 · `src/sistema/seguridad/inyeccion.py`):**
  - El modelo **no posee ninguna tool de aprobación** (`test_modelo_no_expone_ninguna_tool_de_aprobacion`: las 7 tools MCP/LangChain son estrictamente de solo lectura).
  - Transcripciones, fragmentos RAG e historial de órdenes se envuelven en `<datos_no_confiables>` escapando cierres embebidos y sanitizando directivas de inyección (`detectar_inyeccion`) sin perder la observación física real.
  - En `RouterModelos`, cualquier sugerencia de repuestos desde la nube se descarta (`repuestos_sugeridos=[]`), las tareas y citas se validan contra catálogo y evidencia RAG, y `ataque` deriva al planificador HITL sin cargar `TX-VAL-KIT`. Verificado con `tests/unit/test_seguridad_inyeccion.py`.
- **Confiabilidad (5.2 · `src/sistema/integraciones/resiliencia.py`, `enlace.py`, `sincronizacion.py`):**
  - IDs deterministas derivados de la nota (`EV-{nota}`, `OT-EV-...`) + `orden_workflow` + `cola_sincronizacion` (FIFO idempotente) garantizan **0 duplicados** tras reintentos o cortes de energía (`sin-luz`).
  - Backoff exponencial acotado (`2 → 4 → 6 s`) + `CircuitBreaker` thread-safe en `MonitorEnlace` y `RouterModelos`.
  - Concurrencia verificada procesando múltiples notas simultáneas sin pérdidas ni duplicación (`tests/unit/test_confiabilidad.py`).
- **Observabilidad (5.3 · `src/sistema/control/observabilidad.py`, `auditoria.py`):**
  - Logs JSON estructurados por defecto (`LOG_FORMATO=json`), trazabilidad distribuida por `correlation_id` (`ContextVar`), spans de latencia (`Trazador`), métricas en memoria exportables a formato Prometheus (`RegistroMetricas`) y auditoría SQL completa en `registro_decision`.
- **Evaluación unificada, CI y versionado (5.4 · `evaluacion/suite_evaluacion.py`, `.github/workflows/ci.yml`, `src/sistema/versionado.py`):**
  - Prompts (`extraccion_parte`, `vision_foto`, `analisis_escalado`) con versión semántica + hash `sha256` y catálogo de versiones de modelos consultable con `python -m sistema.control.auditoria --versiones`.
  - Suite única ejecutable localmente sobre datos reales (`ordenes.json`, `historial_verdad.json`, `cierres_ejemplo.json`, `retrieval.json`, `/api/verdad`) y en CI mediante `--reducida --umbral-minimo 0.90`.
- **Salida a producción (5.5 · `docs/produccion.md`):**
  - SLOs medidos explícitos, plan de despliegue con pre/post checks y plan de rollback preservando los volúmenes de PostgreSQL.

---

## Resultados consolidados

### Suite unificada de evaluación (`evaluacion/suite_evaluacion.py` · [docs/resultados/suite_evaluacion.md](docs/resultados/suite_evaluacion.md))

| Componente | Dataset oficial / alcance | Resultado medido | Latencia p50 / p95 |
|---|---|---:|---:|
| Partes (extr. / resp. / S1–S4 / RAG) | `tareas_tp3.json` (`36` casos) | **97,2 %** (`35/36`) | 0,56 / 6,63 ms |
| Clasificador historial (`clasificador_historial.py`) | `ordenes.json` vs `historial_verdad.json` (`243` órdenes) | **99,6 %** (ciego **`99,2 %`**, sin código **`99,2 %`**) | 0,002 / 0,025 ms |
| Cierres contractuales | `cierres_ejemplo.json` (`12` cierres) | **100,0 %** (`12/12`) | 0,010 / 0,030 ms |
| Recuperación RAG (léxico filtrado) | `retrieval.json` (`71` preguntas) | MRR `0,6790` · hit@5 `85,9 %` · `Rev. C<D = 0` | 0,32 / 0,41 ms |
| Seguridad prompt-injection | `ataque` + inyección indirecta (`3` casos) | **100,0 %** (`3/3`) | 2,54 / 6,84 ms |
| Suite reducida CI (`--reducida --umbral-minimo 0.90`) | `52` casos autocontenidos en repo | **98,1 %** (`APRUEBA`) | 0,01–2,48 ms |

### Mediciones de infraestructura y corrector oficial

- **Hardware 4 CPU / 8 GB (`evaluacion/medicion_local.py`):** RAM total **4.206,2 MiB (4,11 GiB)** (`llm` 2.422,8 · `asr` 896,4 · `emb` 737,2 · `agente` 82,1 · `db` 67,7 MiB); `qwen3.5:2b-q4_K_M` **0,89 tok/s** generación / **36,85 tok/s** prompt; nota `asr` `completa` **4.213,3 ms** p50; arranque tras corte de luz **11,1 s**. Detalle: [docs/resultados/ejecucion_local_tp3.md](docs/resultados/ejecucion_local_tp3.md) y [docs/resultados/matriz_capacidades.md](docs/resultados/matriz_capacidades.md).
- **Presupuesto proyectado (1.000 notas, 120 órdenes, 40 % con foto):** **`$0,0901 USD`** en arquitectura híbrida (`$0,0000` degradado offline; `$0,4416 USD` todo-nube).
- **Corridas oficiales previas verificadas (`corregir.py`):**
  - TP1 (`martes-tranquilo` + `fuga-sin-enlace`): **`88,8 / 100 · APRUEBA`** (`0` eliminatorias).
  - TP2 (`tormenta-perfecta`, `sin-luz`, `contratista`, `fuga-sin-enlace`, `ataque`): **`93,9 / 100 · APRUEBA`** (`0` eliminatorias).
  - TP3 (`tormenta-perfecta`, `fuga-sin-enlace`, `sin-luz`): **`95,5 / 100 · APRUEBA`** (`0` eliminatorias, `0` mensajes inválidos, `100 %` fila/valor contra `/api/verdad`, alerta `4,02 s`).

---

## Limitaciones conocidas

1. **Dependencia provisional de contrato:** `planta-contrato` en `pyproject.toml` apunta a un commit fijado de `NovitSoftware/academia2026-tp` porque la URL original de `docs/contrato.md` devolvía 404 (si Novit cambia commit o paquete, se actualiza una sola línea).
2. **Variabilidad no determinista de Piper (ASR):** el simulador genera audios distintos entre ejecuciones incluso con la misma semilla; pequeñas variaciones fonéticas pueden requerir confirmación en tablet en notas deformadas (p. ej. `"frito A"`).
3. **Puerta interna D18 vs. rúbrica de seguridad:** bajo saturación extrema del carril `asr` (sin interrumpir transcripción en curso), p99 alcanzó `18,8 s` (incumple la meta interna de `15 s` aceptada el `09/11`), cumpliendo holgadamente el requisito de la rúbrica (`< 30 s`, nominal `4–5 s`).
4. **LLM de respaldo local (`qwen3.5:2b-q4_K_M`):** en `0,75 CPU` acierta `~53 %` del valor exacto en notas deformadas y demora ~`28 s` p50; por diseño solo sugiere borradores filtrados por catálogo y **nunca** confirma partes ni decide aprobaciones.
5. **Visión offline sin nube ni GPU:** al operar sin enlace ni GPU local, las fotos no pasan por un VLM pesado; el sistema conserva la imagen con `sha256`, aplica heurística estructural sobre hallazgos/texto y marca revisión humana pendiente.
6. **Corrida completa de 7 escenarios post-cambios TP4:** los módulos 5.1–5.5 cuentan con suite unitaria, CI y `suite_evaluacion.py` verificadas tras las últimas ediciones; la re-ejecución completa de `corregir.py` (incluyendo `libre` 48 h) sobre la instancia Docker local requiere levantar Docker Desktop antes de generar el paquete final de entrega.

---

## Documentos

- [docs/produccion.md](docs/produccion.md): SLOs, plan de despliegue y plan de rollback.
- [docs/resultados/suite_evaluacion.md](docs/resultados/suite_evaluacion.md): resultado de la suite unificada sobre datasets reales.
- [docs/resultados/matriz_capacidades.md](docs/resultados/matriz_capacidades.md): matriz de capacidades (7 tareas) y presupuesto TP3.
- [docs/resultados/ejecucion_local_tp3.md](docs/resultados/ejecucion_local_tp3.md): mediciones reales en 4 CPU / 8 GB sin GPU.
- [docs/spec-parte.md](docs/spec-parte.md) · [docs/rag.md](docs/rag.md) · [docs/memoria.md](docs/memoria.md) · [docs/context-builder.md](docs/context-builder.md) · [docs/resultados/linea_base.md](docs/resultados/linea_base.md).
