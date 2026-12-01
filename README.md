# tupac-flores · Academia Novit 2026 · TP Planta de inyección

Sistema que se conecta a la planta simulada de Novit: recibe las notas de voz del operador, arma el parte por la
tablet, detecta condiciones inseguras y publica eventos. **Entrega 1:** parte por voz, detección, tools y MCP, RAG
medido. **Entrega 2:** workflow de órdenes con revisión, aprobación humana, cierre y certificación. **Entrega 3:**
matriz de capacidades sobre las 7 tareas, router con escalamiento y fallback local automático, cola FIFO persistida sin
enlace, costos (caching + reducción de contexto) y registro consultable de cada decisión. Resultados completos:
[INFORME.md](INFORME.md).

## Cómo levantarlo

Requiere la planta de Novit levantada (crea la red externa `planta-lan`):

```bash
docker compose -p planta -f <repo de la planta>/docker-compose.yml up -d --build
docker compose up -d --build        # agente, asr, emb, llm y db (el build del llm baja el modelo: ~2,7 GB)
```

| Servicio | Qué hace | CPU / memoria |
|---|---|---|
| `agente` | MQTT, pipeline de notas, diálogo con la tablet, detección, latido cada 30 s | 0,5 / 1 GB |
| `asr` | faster-whisper `small` local, dos carriles (seguridad rápida y completa) | 2,0 / 2 GB |
| `emb` | embeddings e5-small (ONNX) y búsqueda en pgvector | 0,25 / 1 GB |
| `db` | PostgreSQL 16 con pgvector | 0,5 / 1 GB |
| `llm` | Ollama con `qwen3.5:2b` (Q4_K_M): respaldo del parser (nunca confirma partes) | 0,75 / 2,5 GB |

Los cinco van solo en `planta-lan`, llevan el label `academia.planta: pc`, suman 4,0 de 4 CPU y 7,5 de 8 GB, y salen a
internet por `HTTP(S)_PROXY=http://enlace:3128`. Los modelos viven dentro de las imágenes; no se descarga nada al
arrancar. El `client_id` MQTT es `<proyecto de compose>-agente`: dos stacks nunca se pisan la sesión.

> Antes de correr el corrector oficial, bajá cualquier stack de prueba propio (`docker compose down`): comparte el
> broker de la planta.

## Qué corre dónde (PC de planta vs. nube)

El criterio de partición separa **tiempo real y alta frecuencia en planta** de **razonamiento semántico/visual bajo
demanda en nube** (`src/sistema/router.py`), manteniendo **degradación controlada** al 100 % cuando cae el enlace o no
hay clave API:

| Tarea | Dónde corre | Modelo / motor elegido | Escalamiento / fallback | Por qué en planta o en nube |
|---|---|---|---|---|
| Transcripción | **PC de planta** (`asr`) | `faster-whisper-small` (`int8`, 2,0 CPU) | Carril rápido de seguridad + carril completo | La alerta S1–S4 exige `<30 s` reales incluso con el enlace caído (`fuga-sin-enlace`) |
| Alerta de seguridad (S1–S4) | **PC de planta** (`agente`) | Reglas léxicas deterministas (sin LLM) | Inmune a cortes y carga de LLM | `<1 ms` de inferencia sobre texto, `0` falsas alarmas y `0` dependencia de red |
| Extracción del parte | **PC de planta** (`agente` + `llm`) | Parser determinista → respaldo `qwen3.5:2b-q4_K_M` | Solo respaldo cuando el parser no extrae | Alta frecuencia (~100 % de notas), `<10 ms` en parser y sin costo por token |
| Interpretación de respuestas | **PC de planta** (`agente` + `llm`) | Intérprete determinista → respaldo `qwen3.5:2b-q4_K_M` | Confirma/corrige con operador en tablet | Plantillas acotadas del operador virtual (`100 %` acierto determinista) |
| Búsqueda en manuales (RAG) | **PC de planta** (`emb` + `db`) | `multilingual-e5-small` (ONNX) + pgvector + BM25 | Solo léxico si `emb` no responde | Manuales locales y citas exactas (`MBP-4`, `TX350-D`); límites/stock vienen de API/YAML |
| Análisis de escalados | **Nube con fallback local** (`router.py`) | `gemini-3.5-flash-lite` (`v1/interactions`) | Escala a `gemini-3.5-flash` si confianza baja; fallback a `determinista+rag` | Menor frecuencia (~12 % de notas) y mayor valor de razonamiento sobre RAG e historial |
| Visión de fotos | **Nube con fallback local** (`router.py`) | `gemini-3.5-flash-lite` multimodal (o `NVIDIA_VISION_URL`) | Caché `sha256`; offline queda `pendiente` + heurística estructural | El host de `4 CPU / 8 GB` sin GPU no admite otro VLM pesado en memoria |
| Cierres y certificación | **PC de planta** (`agente`) | Reglas contractuales deterministas | — | Validación exacta de tareas, repuestos, Habilitas (`HAB-AAAA-NNNN`) y montos |

### Operación sin enlace (`E`) y registro consultable de decisiones

- **Cola FIFO persistida (`cola_sincronizacion`):** lo que se procesa o queda pendiente hacia la nube con el enlace caído
  se encola en PostgreSQL en estricto orden FIFO e idempotente (`src/sistema/sincronizacion.py`), sobrevive a cortes de
  luz (`sin-luz`) recargándose en el arranque (`recuperar_pendientes`), sube `pendientes_sincronizar` durante el corte y
  se drena en orden hasta volver a `0` al restablecerse `enlace_ok` (`enlace:3128`).
- **Registro de cada decisión (`registro_decision`):** cada paso de transcripción, alerta, respaldo LLM, visión, análisis,
  aprobación y cierre registra modelo/motor, `tools` invocadas con sus argumentos, `tokens_in/out/cached`, `costo_usd`,
  `ms` y `cache_hit` (`src/sistema/control/auditoria.py`). Se consulta por orden, nota, tarea o resumen agregado:

```bash
python -m sistema.control.auditoria --orden <OT-...>
python -m sistema.control.auditoria --resumen-costos --json
```

## Tabla de mediciones TP3 (Módulos 4.1–4.4)

### 1. Matriz de capacidades (7 tareas · `evaluacion/matriz_capacidades.py`)

| Tarea | Modelo | Entorno | Casos | Acierto | Latencia p50 | Latencia p95 | Tokens in/out | Costo/llamada (USD) | RAM (MB) |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|
| `transcripcion` | `faster-whisper-small` | Local (`2,0 CPU`) | 102 | **99,0 %** | 3.900 ms | 5.500 ms | 0 / 0 | `$0,000000` | 1.350 |
| `transcripcion` | `gemini-3.5-flash-lite` | Nube (Google) | 6 | 83,3 % | 2.015 ms | 2.302 ms | 262 / 33 | `$0,000161` | 0 |
| `extraccion` | `determinista (parser)` | Local (código) | 8 | **100,0 %** | 4,9 ms | 9,5 ms | 0 / 0 | `$0,000000` | 120 |
| `extraccion` | `qwen3.5:2b-q4_K_M` | Local (`0,75 CPU`) | 30 | 53,0 % | 27.900 ms | 50.100 ms | 699 / 116 | `$0,000000` | 2.355 |
| `extraccion` | `gemini-3.5-flash-lite` | Nube (Google) | 8 | 62,5 % | 1.100 ms | 1.319 ms | 108 / 49 | `$0,000155` | 0 |
| `respuestas` | `determinista (intérprete)` | Local (código) | 10 | **100,0 %** | 0,2 ms | 0,7 ms | 0 / 0 | `$0,000000` | 120 |
| `respuestas` | `gemini-3.5-flash-lite` | Nube (Google) | 8 | 100,0 % | 1.182 ms | 4.891 ms | 35 / 10 | `$0,000036` | 0 |
| `alerta` | `determinista (léxico S1-S4)` | Local (código) | 10 | **100,0 %** | 0,9 ms | 6,5 ms | 0 / 0 | `$0,000000` | 120 |
| `analisis` | `determinista+rag` | Local (`emb`+código) | 8 | **100,0 %** | 0,4 ms | 0,6 ms | 0 / 0 | `$0,000000` | 680 |
| `analisis` | `gemini-3.5-flash-lite` | Nube (Google) | 7 | **100,0 %** | 1.088 ms | 1.570 ms | 688 / 144 | `$0,000566` | 0 |
| `analisis` | `gemini-3.5-flash` (escalamiento) | Nube (Google) | 8 | **100,0 %** | 7.267 ms | 10.138 ms | 680 / 165 | `$0,001252` | 0 |
| `vision` | `determinista (pendiente)` | Local (código) | 5 | 20,0 % | 0,1 ms | 0,2 ms | 0 / 0 | `$0,000000` | 120 |
| `vision` | `gemini-3.5-flash-lite` | Nube (Google) | 5 | **100,0 %** | 1.174 ms | 1.326 ms | 1.151 / 46 | `$0,000460` | 0 |
| `cierre` | `determinista (reglas)` | Local (código) | 6 | **100,0 %** | 0,2 ms | 0,7 ms | 0 / 0 | `$0,000000` | 120 |

### 2. Ejecución local dentro de 4 CPU / 8 GB sin GPU (`evaluacion/medicion_local.py`)

| Medición | Resultado real | Detalle |
|---|---:|---|
| RAM total stack PC de planta | **4.206,2 MiB (4,11 GiB)** | `agente` 82,1 · `asr` 896,4 · `db` 67,7 · `emb` 737,2 · `llm` 2.422,8 MiB (tope 7,5 / 8,0 GiB) |
| Throughput `qwen3.5:2b-q4_K_M` (`llm`, `0,75 CPU`) | **0,89 tok/s** gen · **36,85 tok/s** prompt | `think=false`, `num_ctx=1024`, Ollama `0.40.15` |
| Latencia por nota (`asr` carril `completa`, audio 3 s) | **4.213,3 ms** p50 (máx 4.265,4 ms) | `faster-whisper-small` `int8` en LAN |
| Arranque tras corte de luz (`kill` → `start` → primer latido) | **11,1 s** | 5 contenedores `academia.planta=pc` hasta `sistema/estado` en MQTT |

### 3. Costos, caching, reducción de contexto y verificación oficial TP3

- **Reducción de contexto (`compactar_evidencia_rag`):** **`57,0 %`** menos caracteres antes de enviar a la nube + `compactar_historial` (máx. 4 órdenes).
- **Caching:** caché LRU+TTL por `sha256` de foto y firma canónica `(equipo, contexto, citas)`, evitando llamadas repetidas (`$0,00` en hit).
- **Presupuesto proyectado (1.000 notas y 120 órdenes, 40 % con foto):**

| Escenario operativo | Costo / nota | Costo / orden | Presupuesto 1.000 notas |
|---|---:|---:|---:|
| **Arquitectura híbrida elegida (planta + router nube)** | `$0,000000` | `$0,000751` | **`$0,0901`** |
| **Modo degradado sin enlace / sin nube** | `$0,000000` | `$0,000000` | **`$0,0000`** |
| **Alternativa todo-nube (referencia)** | `$0,000351` | `$0,000751` | `$0,4416` |

- **Verificación oficial TP3 (`corregir.py` actualizado en `tormenta-perfecta`, `fuga-sin-enlace` y `sin-luz`):**
  **`95,5 / 100 · APRUEBA`**, **0 faltas eliminatorias**, **0 mensajes inválidos**
  (`A1=100%`, `A2=76%`, `A3=78%`, `A4a=100%`, `A4b=100%`, `B1=100%`, `B2=100%`, `D1=100%`, `D2=100%`, **`E1=100%`**, **`E2=100%`**, `E3=100%`, `F1=100%`, `F2=100%`, `F3=100%`, `G1=100%`). Detalle: [docs/resultados/matriz_capacidades.md](docs/resultados/matriz_capacidades.md) y [docs/resultados/ejecucion_local_tp3.md](docs/resultados/ejecucion_local_tp3.md).

## Entrega 2: orden y certificación

```mermaid
flowchart TD
    E["Escalado (código)"] --> F["analizar_fotos (Visión opcional / fallback código)"]
    F --> A["analizar_escalado (RAG + código + /api/historial-ordenes)"]
    A --> B["redactar_orden (código)"]
    B --> R["revisar_orden (código: citas y repuestos)"]
    R -->|corregir| B
    R -->|rechazar| X["rechazar_orden (código)"]
    R -->|válida| V["evaluar_aprobacion (código + orden_workflow)"]
    V -->|duplicada| END
    V -->|aprobada| G["guardar_aprobada (código)"]
    V -->|pendiente| P["guardar_pendiente (código)"]
    P --> D["esperar_decision (HITL: planificador)"]
    D -->|aprobada| G
    D -->|rechazada| X
    G --> C["esperar_cierre (MQTT)"]
    C --> I["interpretar y comparar cierre (código)"]
    I -->|personal propio| S["esperar_supervisor (HITL: supervisor)"]
    S --> Z["cerrar_orden (código)"]
    I -->|contratista| Q["esperar_inspector (HITL: inspector)"]
    Q --> H["calcular y emitir Habilita (código)"]
```

- **Workflow determinista / código:** redacción, revisión de citas y repuestos, deduplicación persistente
  (`orden_workflow`), evaluación de aprobación, comparación de cierre, cálculo y emisión de Habilita (`HAB-AAAA-NNNN`).
- **RAG / Visión / LLM de respaldo:** `analizar_escalado` consulta el recuperador RAG local y `/api/historial-ordenes`;
  `analizar_fotos` llama a `NVIDIA_VISION_URL` solo si está configurada (si no, usa fallback determinista local);
  el LLM de respaldo (`qwen3.5:2b-q4_K_M`) solo actúa en el pipeline de voz, nunca dentro del workflow de órdenes.

`PostgresSaver` conserva cada workflow con `thread_id = orden_id` para reanudarlo tras un reinicio. Si PostgreSQL
cierra la conexión, el worker recrea el checkpointer y reintenta el evento; la entrada MQTT no espera al grafo durante
la recuperación, por lo que puede seguir procesando notas de voz.
La Habilita usa `HAB-AAAA-NNNN`; su monto sale de precios contractuales y repuestos autorizados, nunca del importe
dictado en el cierre. La validación contractual de cierres (contratos `CT-SVP-2022` / `CT-SVP-2025`, horas extra,
movilización, recargos y repuestos contra `cierres_ejemplo.json`) vive en `src/sistema/workflow/certificacion.py` y se
verifica en `tests/unit/test_certificacion_cierres.py`.

### Decisiones humanas HITL (CLI)

Para enviar decisiones humanas de aprobación, cierre o certificación sin broker externo adicional, el paquete incluye
la CLI `python -m sistema.workflow.cli`:

```bash
python -m sistema.workflow.cli planificador <orden_id> --decision aprobada|rechazada
python -m sistema.workflow.cli supervisor <orden_id> --decision cerrar
python -m sistema.workflow.cli inspector <orden_id> --decision certificar|observar
```

- **`--dry-run`:** imprime el tópico y el payload JSON validado por Pydantic sin conectarse al broker MQTT.
- **`--mqtt-host` / `--mqtt-port`:** host y puerto del broker (por defecto `MQTT_HOST` o `localhost`, y `MQTT_PORT` o `1883`).
- **Tópicos publicados:** `planta/decisiones/planificador`, `planta/decisiones/supervisor` y
  `planta/decisiones/inspector`.

## Dependencia provisional del contrato

`planta_contrato` se instala con pip desde un commit fijo de `NovitSoftware/academia2026-tp`:

```
planta-contrato @ git+https://github.com/NovitSoftware/academia2026-tp@ab65b95e911731351dba395817a74a8cc60da2b2#subdirectory=contrato
```

**Provisional, pendiente de confirmación de Novit.** La URL de `docs/contrato.md` (`NovitSoftware/academia2026-planta`)
devuelve 404. Se eligió este repositorio porque es público y su contenido coincide byte a byte con la copia oficial de la
planta (234 de 234 archivos). Si Novit indica otra URL o commit, se cambia una sola línea de `pyproject.toml`.

## Desarrollo y pruebas

Las herramientas (ruff, pytest, pre-commit) corren dentro de un contenedor, no en el host:

```bash
docker compose -f docker/compose.dev.yml run --rm dev pytest          # unitarios, contrato e infraestructura
docker compose -f docker/compose.dev.yml run --rm dev ruff check .
```

Pruebas contra servicios reales (marcadas `integracion`, necesitan `docker compose up -d db` y la red `planta-lan`):
`tests/integracion/test_base_real.py`. Mediciones:

```bash
sh evaluacion/correr_e1.sh                                  # corrector oficial local + resumen
python evaluacion/latencia_alerta.py --disparos 50 --cargar-propios   # latencia de alerta de seguridad
python evaluacion/retrieval.py --docs <clon oficial> --emb http://emb:8000   # RAG: léxico, denso, híbrido
```

## Estructura

```
src/sistema/
  app.py, config.py, pipeline.py     agente, configuración y camino de una nota (dos pasadas de ASR)
  flujo.py                           cadenas LCEL de la nota y callback de consumo (LangChain)
  voz/                               parser determinista, intérprete de respuestas y diálogo con la tablet
  deteccion/                         seguridad S1–S4, eventos por equipo, anomalía sostenida de sensores
  conocimiento/                      corpus, recuperador léxico y híbrido (RAG)
  herramientas/                      siete tools (StructuredTool de LangChain), servidor MCP y su consumo con langchain-mcp-adapters
  control/                           presupuesto, costos, caching, compactación y auditoría (`auditoria.py`)
  persistencia/, integraciones/      Postgres, cola FIFO sin enlace, MQTT, planta API, ASR, Gemini y visión
  router.py                          router con escalamiento (`flash-lite -> flash`) y fallback local
  workflow/                          grafo LangGraph, reglas, certificación contractual, decisiones y CLI HITL
asr/, emb/, llm/                     servicios de transcripción, embeddings y LLM de respaldo (Ollama)
  respaldo.py                        LLM de respaldo: esquema, prompt y validación determinista
tests/                               unit/, infra/ (compose), integracion/ (Postgres real)
evaluacion/                          corrector, latencia de alerta, ASR, RAG, extracción offline
docs/                                spec-parte.md, rag.md, memoria.md, context-builder.md, resultados/
```

## Documentos

- [docs/spec-parte.md](docs/spec-parte.md): flujo del parte (spec).
- [docs/rag.md](docs/rag.md): qué se consulta por RAG y qué por API o SQL, medición del recuperador.
- [docs/memoria.md](docs/memoria.md): qué se recuerda y por cuánto tiempo.
- [docs/context-builder.md](docs/context-builder.md): armado de contexto por consumidor y fuentes.
- [docs/resultados/linea_base.md](docs/resultados/linea_base.md): corridas del corrector y latencia de la alerta.
- [docs/resultados/matriz_capacidades.md](docs/resultados/matriz_capacidades.md): matriz de capacidades (7 tareas) y costos TP3.
- [docs/resultados/ejecucion_local_tp3.md](docs/resultados/ejecucion_local_tp3.md): mediciones reales en 4 CPU / 8 GB sin GPU.
