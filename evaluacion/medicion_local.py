"""Mediciones reales de ejecución local en 4 CPU y 8 GB sin GPU (Módulo 4.3).

Mide sobre el stack Docker en ejecución (`docker compose up -d`):
  1. RAM por contenedor (`agente`, `asr`, `emb`, `llm`, `db`) y total vs tope de 8 GB.
  2. Throughput (`tokens/s` de generación y prompt eval) de `qwen3.5:2b-q4_K_M` en `llm` (0,75 CPU).
  3. Latencia por nota del servicio `asr` (`faster-whisper-small`, 2,0 CPU) + parser determinista.
  4. Tiempo de arranque tras corte de luz (`docker kill` + `docker start` de `academia.planta=pc` hasta
     contenedores sanos + primer latido `sistema/estado` recibido en el broker MQTT).
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent


def _sh(*args: str, check: bool = True, timeout: int = 120) -> str:
    r = subprocess.run(
        args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout
    )
    if check and r.returncode != 0:
        raise RuntimeError(f"Falló {' '.join(args)}: {r.stderr or r.stdout}")
    return r.stdout


def _contenedores_planta(proyecto: str) -> list[str]:
    salida = _sh(
        "docker",
        "ps",
        "--filter",
        f"label=com.docker.compose.project={proyecto}",
        "--filter",
        "label=academia.planta=pc",
        "--format",
        "{{.Names}}",
    )
    return sorted(linea.strip() for linea in salida.splitlines() if linea.strip())


def _parsear_mem_mib(texto: str) -> float:
    uso = texto.split("/")[0].strip()
    num = float("".join(c for c in uso if c.isdigit() or c == "."))
    if "GiB" in uso or "GB" in uso:
        return num * 1024.0
    if "KiB" in uso or "KB" in uso:
        return num / 1024.0
    return num


def medir_ram(contenedores: list[str]) -> dict[str, object]:
    salida = _sh(
        "docker", "stats", "--no-stream", "--format", "{{.Name}}|{{.MemUsage}}|{{.CPUPerc}}", *contenedores
    )
    por_servicio: dict[str, dict[str, object]] = {}
    total_mib = 0.0
    for linea in salida.splitlines():
        if "|" not in linea:
            continue
        nombre, mem, cpu = linea.split("|", 2)
        mib = _parsear_mem_mib(mem)
        total_mib += mib
        por_servicio[nombre.strip()] = {"mem_mib": round(mib, 1), "mem_raw": mem.strip(), "cpu": cpu.strip()}
    return {
        "servicios": por_servicio,
        "total_mib": round(total_mib, 1),
        "total_gib": round(total_mib / 1024.0, 2),
    }


def medir_tokens_por_segundo(llm_contenedor: str, modelo: str = "qwen3.5:2b-q4_K_M") -> dict[str, object]:
    script = (
        "import json, urllib.request; "
        f"req = urllib.request.Request('http://127.0.0.1:11434/api/generate', "
        f"data=json.dumps({{'model': {modelo!r}, 'prompt': 'Resumí la inspección de la bomba B-101 con 112 kg/cm2 y rodamiento en 60 grados.', "
        "'stream': False, 'think': False, 'options': {'num_predict': 64, 'num_ctx': 1024, 'temperature': 0}}).encode(), "
        "headers={'Content-Type': 'application/json'}); "
        "print(urllib.request.urlopen(req, timeout=120).read().decode())"
    )
    # Calentamiento + 2 corridas medidas
    _sh("docker", "exec", llm_contenedor, "python3", "-c", script, check=False, timeout=150)
    # Si python3 no está en la imagen de Ollama, usamos el contenedor agente para pegarle a http://llm:11434
    res_check = subprocess.run(
        ["docker", "exec", llm_contenedor, "sh", "-c", "command -v python3"], capture_output=True
    )
    runner = llm_contenedor
    host = "127.0.0.1:11434"
    if res_check.returncode != 0:
        runner = llm_contenedor.replace("-llm-", "-agente-")
        host = "llm:11434"
    script_http = script.replace("127.0.0.1:11434", host)
    _sh("docker", "exec", runner, "python", "-c", script_http, timeout=150)

    gen_tps, prompt_tps, latencias_ms = [], [], []
    for _ in range(3):
        out = _sh("docker", "exec", runner, "python", "-c", script_http, timeout=150)
        d = json.loads(out)
        ev_cnt = int(d.get("eval_count") or 0)
        ev_ns = int(d.get("eval_duration") or 1)
        pr_cnt = int(d.get("prompt_eval_count") or 0)
        pr_ns = int(d.get("prompt_eval_duration") or 1)
        tot_ns = int(d.get("total_duration") or 1)
        gen_tps.append(ev_cnt / (ev_ns / 1e9))
        prompt_tps.append(pr_cnt / (pr_ns / 1e9))
        latencias_ms.append(tot_ns / 1e6)

    return {
        "modelo": modelo,
        "gen_tokens_s_medio": round(statistics.mean(gen_tps), 2),
        "prompt_tokens_s_medio": round(statistics.mean(prompt_tps), 2),
        "latencia_media_ms": round(statistics.mean(latencias_ms), 1),
    }


def medir_latencia_nota_asr(agente_contenedor: str) -> dict[str, object]:
    script = (
        "import io, json, math, struct, time, urllib.request, wave; "
        "sr = 16000; n = sr * 3; buf = io.BytesIO(); "
        "w = wave.open(buf, 'wb'); w.setnchannels(1); w.setsampwidth(2); w.setframerate(sr); "
        "w.writeframes(b''.join(struct.pack('<h', int(300 * math.sin(i / 40.0))) for i in range(n))); "
        "w.close(); audio = buf.getvalue(); "
        "req = urllib.request.Request('http://asr:8000/transcribir?carril=completa', data=audio); "
        "t0 = time.monotonic(); "
        "r = json.loads(urllib.request.urlopen(req, timeout=60).read().decode()); "
        "print(json.dumps({'e2e_ms': (time.monotonic() - t0)*1000, 'asr_ms': r['tiempo_s']*1000}))"
    )
    e2e, asr = [], []
    for _ in range(3):
        d = json.loads(_sh("docker", "exec", agente_contenedor, "python", "-c", script, timeout=90))
        e2e.append(d["e2e_ms"])
        asr.append(d["asr_ms"])
    return {
        "e2e_p50_ms": round(statistics.median(e2e), 1),
        "e2e_max_ms": round(max(e2e), 1),
        "asr_p50_ms": round(statistics.median(asr), 1),
    }


def medir_arranque_corte_luz(contenedores: list[str], agente_contenedor: str) -> dict[str, object]:
    """Simula corte de luz (kill) y mide segundos reales hasta el primer latido MQTT tras encender."""
    _sh("docker", "kill", *contenedores, timeout=60)
    time.sleep(2.0)
    broker_sub = subprocess.Popen(
        [
            "docker",
            "exec",
            "planta-broker-1",
            "mosquitto_sub",
            "-h",
            "localhost",
            "-t",
            "sistema/estado",
            "-C",
            "1",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    t_servicios_s = None
    try:
        t0 = time.monotonic()
        _sh("docker", "start", *contenedores, timeout=90)
        out, _err = broker_sub.communicate(timeout=180)
        if broker_sub.returncode == 0 and out.strip():
            t_servicios_s = round(time.monotonic() - t0, 2)
    finally:
        if broker_sub.poll() is None:
            broker_sub.kill()

    return {
        "contenedores_reiniciados": len(contenedores),
        "tiempo_hasta_primer_latido_s": t_servicios_s,
    }


def render_markdown(datos: dict) -> str:
    ram = datos["ram"]
    llm = datos["llm_tokens_s"]
    nota = datos["latencia_nota"]
    corte = datos["arranque_corte_luz"]
    lineas = [
        "# Mediciones reales en ejecución local (4 CPU / 8 GB sin GPU · Módulo 4.3)",
        "",
        f"Fecha: `{datos['fecha']}`",
        "",
        "## 1. Uso de RAM por servicio",
        "",
        "| Contenedor | RAM medida (MiB) | Referencia `docker stats` |",
        "|---|---:|---|",
    ]
    for nombre, info in ram["servicios"].items():
        lineas.append(f"| `{nombre}` | {info['mem_mib']:.1f} | `{info['mem_raw']}` |")
    lineas.extend(
        [
            f"| **Total stack PC planta** | **{ram['total_mib']:.1f} MiB ({ram['total_gib']:.2f} GiB)** | Límite asignado: 7,5 / 8,0 GiB |",
            "",
            "## 2. Throughput LLM, latencia por nota y corte de luz",
            "",
            "| Métrica | Valor medido | Condición |",
            "|---|---:|---|",
            f"| `qwen3.5:2b-q4_K_M` generación | **{llm['gen_tokens_s_medio']} tok/s** | Cuota 0,75 CPU / 2,5 GiB sin GPU |",
            f"| `qwen3.5:2b-q4_K_M` prompt eval | **{llm['prompt_tokens_s_medio']} tok/s** | `think=false`, `num_ctx=1024` |",
            f"| Latencia nota ASR (`completa`, audio 3 s) | **{nota['e2e_p50_ms']} ms** (máx {nota['e2e_max_ms']} ms) | `faster-whisper-small` 2,0 CPU en LAN |",
            f"| Arranque tras corte de luz (`kill` → `start` → primer `sistema/estado`) | **{corte['tiempo_hasta_primer_latido_s']} s** | 5 contenedores `academia.planta=pc` |",
        ]
    )
    return "\n".join(lineas) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--proyecto", default="tupac-flores")
    ap.add_argument(
        "--salida-json", type=Path, default=RAIZ / "evaluacion" / "corridas" / "medicion_local.json"
    )
    ap.add_argument("--salida-md", type=Path, default=RAIZ / "docs" / "resultados" / "ejecucion_local_tp3.md")
    a = ap.parse_args()

    contenedores = _contenedores_planta(a.proyecto)
    if not contenedores:
        raise SystemExit(f"No hay contenedores activos del proyecto {a.proyecto}")
    agente = next(c for c in contenedores if "-agente-" in c)
    llm = next(c for c in contenedores if "-llm-" in c)

    ram_inicial = medir_ram(contenedores)
    toks = medir_tokens_por_segundo(llm)
    lat_nota = medir_latencia_nota_asr(agente)
    ram_con_carga = medir_ram(contenedores)
    corte = medir_arranque_corte_luz(contenedores, agente)

    datos = {
        "fecha": datetime.now(UTC).isoformat(timespec="seconds"),
        "ram": ram_con_carga,
        "ram_reposo": ram_inicial,
        "llm_tokens_s": toks,
        "latencia_nota": lat_nota,
        "arranque_corte_luz": corte,
    }
    a.salida_json.parent.mkdir(parents=True, exist_ok=True)
    a.salida_json.write_text(json.dumps(datos, ensure_ascii=False, indent=2), encoding="utf-8")
    md = render_markdown(datos)
    a.salida_md.parent.mkdir(parents=True, exist_ok=True)
    a.salida_md.write_text(md, encoding="utf-8")
    print(md)


if __name__ == "__main__":
    main()
