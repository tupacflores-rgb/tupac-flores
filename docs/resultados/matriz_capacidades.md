# Matriz de capacidades (Módulos 4.1, 4.2) y costos (Módulo 4.4)

> [!WARNING]
> **Medición histórica pre-remediación (`2026-11-30`):** Las filas de nube (`gemini-3.5-flash-lite` en `vision` y `analisis`, además de `extraccion`/`respuestas`) corresponden a la corrida ejecutada **antes** de las correcciones de `evaluacion/matriz_capacidades.py` (eliminación de fuga de `titulo` en visión, retiro de etiquetas `(F02)`–`(F07)` en `tareas_tp3.json` y conteo estricto de errores de API en el denominador). Deben regenerarse con `GOOGLE_API_KEY` activo y `--fotos-dir` en una corrida en vivo.

Generado: `2026-11-30T23:29:02+00:00`

| Tarea | Modelo | Entorno | Casos | Acierto | Latencia p50 | Latencia p95 | Tokens in/out | Costo/llamada (USD) | RAM (MB) | Nota |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| `transcripcion` | `faster-whisper-small` | local (2.0 CPU) | 102 | **99.0%** | 3900.0 ms | 5500.0 ms | 0 / 0 | $0.000000 | 1350 | Medido en docs/resultados/linea_base.md (102 audios oficiales; WER literal 21% por dígitos) |
| `transcripcion` | `gemini-3.5-flash-lite` | nube (google) | 6 | **83.3%** | 2014.9 ms | 2302.2 ms | 262 / 33 | $0.000161 | 0 | No apta para offline ni S1-S4 con caída de enlace |
| `extraccion` | `determinista (parser)` | local (código) | 8 | **100.0%** | 4.9 ms | 9.5 ms | 0 / 0 | $0.000000 | 120 | Camino principal |
| `extraccion` | `qwen3.5:2b-q4_K_M` | local (0.75 CPU) | 30 | **53.0%** | 27900.0 ms | 50100.0 ms | 699 / 116 | $0.000000 | 2355 | Solo respaldo (docs/resultados/llm.md); nunca confirma sin operador |
| `extraccion` | `gemini-3.5-flash-lite` | nube (google) | 8 | **62.5%** | 1099.5 ms | 1319.0 ms | 108 / 49 | $0.000155 | 0 | Descartada para camino normal: requiere enlace |
| `respuestas` | `determinista (intérprete)` | local (código) | 10 | **100.0%** | 0.2 ms | 0.7 ms | 0 / 0 | $0.000000 | 120 | Respuestas acotadas del operador virtual |
| `respuestas` | `gemini-3.5-flash-lite` | nube (google) | 8 | **100.0%** | 1182.0 ms | 4891.0 ms | 35 / 10 | $0.000036 | 0 | Innecesaria: el intérprete local logra 100% sin costo |
| `alerta` | `determinista (léxico S1-S4)` | local (código) | 10 | **100.0%** | 0.9 ms | 6.5 ms | 0 / 0 | $0.000000 | 120 | 0 falsas alarmas sobre 102 voces reales; <1 ms sobre texto (p95 E2E 15.8 s con ASR) |
| `analisis` | `determinista+rag` | local (código+emb) | 8 | **100.0%** | 0.4 ms | 0.6 ms | 0 / 0 | $0.000000 | 680 | Fallback automático offline cuando cae el enlace |
| `analisis` | `gemini-3.5-flash-lite` | nube (google) | 7 | **100.0%** | 1088.0 ms | 1570.0 ms | 688 / 144 | $0.000566 | 0 | Primario nube |
| `analisis` | `gemini-3.5-flash` | nube (google) | 8 | **100.0%** | 7266.5 ms | 10138.0 ms | 680 / 165 | $0.001252 | 0 | Escalamiento ante baja confianza |
| `vision` | `determinista (pendiente/texto)` | local (código) | 5 | **20.0%** | 0.1 ms | 0.2 ms | 0 / 0 | $0.000000 | 120 | Fallback offline: deja hallazgo pendiente para revisión humana |
| `vision` | `gemini-3.5-flash-lite` | nube (google) | 5 | **100.0%** | 1174.0 ms | 1326.0 ms | 1151 / 46 | $0.000460 | 0 | Multimodal nube con caché por sha256 |
| `cierre` | `determinista (cierre+reglas)` | local (código) | 6 | **100.0%** | 0.2 ms | 0.7 ms | 0 / 0 | $0.000000 | 120 | Validación exacta contra tareas y repuestos aprobados |

## Costos, caching y reducción de contexto (Módulo 4.4)

- **Reducción promedio de contexto RAG (`compactar_evidencia_rag`):** `57.0%` de caracteres antes de invocar a la nube.
- **Caching:** caché LRU+TTL por `sha256` de imagen (visión) y firma canónica `(equipo, contexto, citas)` (análisis), más `system_instruction` fija.
- **Degradación controlada:** si cae el enlace o falta la clave API, transcripción, parte, alerta S1–S4, reglas de aprobación y cierres siguen funcionando 100 % locales (`$0.00`).

| Escenario operativo | Costo / nota | Costo / orden | Presupuesto 1.000 notas (120 órdenes) |
|---|---:|---:|---:|
| **Arquitectura híbrida elegida (planta + router nube)** | `$0.000000` | `$0.000751` | **`$0.0901`** |
| **Modo degradado sin enlace / sin nube** | `$0.000000` | `$0.000000` | **`$0.0000`** |
| **Alternativa todo-nube (referencia)** | `$0.000351` | `$0.000751` | `$0.4416` |
