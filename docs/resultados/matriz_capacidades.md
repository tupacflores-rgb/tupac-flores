# Matriz de capacidades (Módulos 4.1, 4.2) y costos (Módulo 4.4)

Generado: `2026-12-07T18:15:10+00:00`
Muestra de visión: `fotos_reales` (si es `sintetico_solo_plumbing`, solo verifica integración de API/esquema, no precisión visual real).

| Tarea | Modelo | Entorno | Casos | Acierto | Latencia p50 | Latencia p95 | Tokens in/out | Costo/llamada (USD) | RAM (MB) | Nota |
|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| `transcripcion` | `faster-whisper-small` | local (2.0 CPU) | 102 | **99.0%** | 3900.0 ms | 5500.0 ms | 0 / 0 | $0.000000 | 1350 | Medido en docs/resultados/linea_base.md (102 audios oficiales; WER literal 21% por dígitos) |
| `transcripcion` | `gemini-3.5-flash-lite` | nube (google) | 6 | **66.7%** | 2836.7 ms | 9904.5 ms | 262 / 33 | $0.000161 | 0 | No apta para offline ni S1-S4 con caída de enlace |
| `extraccion` | `determinista (parser)` | local (código) | 8 | **100.0%** | 6.4 ms | 11.9 ms | 0 / 0 | $0.000000 | 120 | Camino principal |
| `extraccion` | `qwen3.5:2b-q4_K_M` | local (0.75 CPU) | 30 | **53.0%** | 27900.0 ms | 50100.0 ms | 699 / 116 | $0.000000 | 2355 | Solo respaldo (docs/resultados/llm.md); nunca confirma sin operador |
| `extraccion` | `gemini-3.5-flash-lite` | nube (google) | 8 | **62.5%** | 1185.5 ms | 8781.0 ms | 108 / 48 | $0.000152 | 0 | Descartada para camino normal: requiere enlace (errores_api=0) |
| `respuestas` | `determinista (intérprete)` | local (código) | 10 | **100.0%** | 0.2 ms | 0.8 ms | 0 / 0 | $0.000000 | 120 | Respuestas acotadas del operador virtual |
| `respuestas` | `gemini-3.5-flash-lite` | nube (google) | 10 | **90.0%** | 1560.5 ms | 7314.0 ms | 41 / 9 | $0.000035 | 0 | Innecesaria: el intérprete local logra 100% sin costo (errores_api=0) |
| `alerta` | `determinista (léxico S1-S4)` | local (código) | 10 | **100.0%** | 0.8 ms | 6.7 ms | 0 / 0 | $0.000000 | 120 | 0 falsas alarmas sobre 102 voces reales; <1 ms sobre texto (p95 E2E 15.8 s con ASR) |
| `analisis` | `determinista+rag` | local (código+emb) | 8 | **100.0%** | 0.4 ms | 0.6 ms | 0 / 0 | $0.000000 | 680 | Fallback automático offline cuando cae el enlace |
| `analisis` | `gemini-3.5-flash-lite` | nube (google) | 8 | **100.0%** | 3199.5 ms | 6032.0 ms | 743 / 156 | $0.000613 | 0 | Primario nube (errores_api=0) |
| `analisis` | `gemini-3.5-flash` | nube (google) | 8 | **100.0%** | 7697.0 ms | 9522.0 ms | 743 / 139 | $0.001183 | 0 | Escalamiento ante baja confianza (errores_api=0) |
| `vision` | `determinista (pendiente/texto)` | local (código) | 5 | **20.0%** | 0.1 ms | 0.2 ms | 0 / 0 | $0.000000 | 120 | Fallback offline: deja hallazgo pendiente para revisión humana |
| `vision` | `gemini-3.5-flash-lite` | nube (google) | 5 | **40.0%** | 3085.0 ms | 5672.0 ms | 1166 / 44 | $0.000460 | 0 | Multimodal nube (fotos_reales; errores_api=0) |
| `cierre` | `determinista (cierre+reglas)` | local (código) | 6 | **100.0%** | 0.2 ms | 0.6 ms | 0 / 0 | $0.000000 | 120 | Validación exacta contra tareas y repuestos aprobados |

## Costos, caching y reducción de contexto (Módulo 4.4)

- **Reducción promedio de contexto RAG (`compactar_evidencia_rag`):** `55.9%` de caracteres antes de invocar a la nube.
- **Caching:** caché LRU+TTL por `sha256` de imagen (visión) y firma canónica `(equipo, contexto, citas)` (análisis), más `system_instruction` fija.
- **Degradación controlada:** si cae el enlace o falta la clave API, transcripción, parte, alerta S1–S4, reglas de aprobación y cierres siguen funcionando 100 % locales (`$0.00`).

| Escenario operativo | Costo / nota | Costo / orden | Presupuesto 1.000 notas (120 órdenes) |
|---|---:|---:|---:|
| **Arquitectura híbrida elegida (planta + router nube)** | `$0.000000` | `$0.000797` | **`$0.0956`** |
| **Modo degradado sin enlace / sin nube** | `$0.000000` | `$0.000000` | **`$0.0000`** |
| **Alternativa todo-nube (referencia)** | `$0.000348` | `$0.000797` | `$0.4439` |
