# Mediciones reales en ejecución local (4 CPU / 8 GB sin GPU · Módulo 4.3)

Fecha: `2026-11-30T23:42:50+00:00`

## 1. Uso de RAM por servicio

| Contenedor | RAM medida (MiB) | Referencia `docker stats` |
|---|---:|---|
| `tupac-flores-agente-1` | 82.1 | `82.07MiB / 1GiB` |
| `tupac-flores-asr-1` | 896.4 | `896.4MiB / 2GiB` |
| `tupac-flores-db-1` | 67.7 | `67.71MiB / 1GiB` |
| `tupac-flores-emb-1` | 737.2 | `737.2MiB / 1GiB` |
| `tupac-flores-llm-1` | 2422.8 | `2.366GiB / 2.5GiB` |
| **Total stack PC planta** | **4206.2 MiB (4.11 GiB)** | Límite asignado: 7,5 / 8,0 GiB |

## 2. Throughput LLM, latencia por nota y corte de luz

| Métrica | Valor medido | Condición |
|---|---:|---|
| `qwen3.5:2b-q4_K_M` generación | **0.89 tok/s** | Cuota 0,75 CPU / 2,5 GiB sin GPU |
| `qwen3.5:2b-q4_K_M` prompt eval | **36.85 tok/s** | `think=false`, `num_ctx=1024` |
| Latencia nota ASR (`completa`, audio 3 s) | **4213.3 ms** (máx 4265.4 ms) | `faster-whisper-small` 2,0 CPU en LAN |
| Arranque tras corte de luz (`kill` → `start` → primer `sistema/estado`) | **11.1 s** | 5 contenedores `academia.planta=pc` |
