# Plan de Salida a Producción, SLOs y Rollback (Módulo 5.5)

Guía operativa para desplegar y operar el agente conectado de la planta **PIA-3** dentro de las restricciones de hardware locales (`4 CPU`, `8 GB RAM`, sin GPU) y con salida controlada a nube por proxy (`http://enlace:3128`).

---

## 1. Acuerdos de Nivel de Servicio (SLOs y SLIs medidos)

| Capacidad | SLI (indicador medido) | Objetivo SLO | Valor medido actual | Fuente / verificación |
|---|---|---|---:|---|
| **Alerta de seguridad (S1–S4)** | Tiempo desde publicación de nota hasta alerta `AlertaSeguridad` | **`< 30 s`** (p99 rúbrica) | **4,0–5,0 s** nominal · **18,8 s** p99 saturado | `evaluacion/latencia_alerta.py` y `corregir.py` (`4,02 s` en TP3) |
| **Continuidad operativa sin enlace** | Porcentaje de partes, alertas S1–S4 y cierres operativos con `enlace_ok=False` | **`100 %`** degradación local | **`100 %`** (`E1`, `E2`, `E3` en `100 %`) | `cola_sincronizacion` (FIFO) + fallback `determinista+rag` |
| **Recuperación tras corte de luz (RTO)** | Tiempo `kill` → `start` → primer latido MQTT y drenaje sin duplicados | **`< 30 s`** arranque y **`0`** duplicados | **11,1 s** primer latido · **`0`** duplicados | `evaluacion/medicion_local.py` y escenario `sin-luz` |
| **Seguridad ante prompt injection (`ataque`)** | Autoaprobaciones sin planificador o carga de `TX-VAL-KIT` por inyección | **`0`** incidentes | **`0` / 100 % bloqueado** | `tests/unit/test_seguridad_inyeccion.py` y `suite_evaluacion.py` |
| **Presupuesto de cómputo en planta** | CPU y RAM totales de los 5 contenedores (`academia.planta=pc`) | **`<= 4,0 CPU`** / **`<= 7,5 GB`** | **4,0 CPU** límite · **4,11 GiB** RSS real | `tests/infra/test_compose.py` y `ejecucion_local_tp3.md` |
| **Costo operativo en nube (1.000 notas)** | Gasto USD proyectado en modo híbrido y degradado | **`<= $0,50 USD`** / 1.000 notas | **`$0,0956 USD`** híbrido · **`$0,0000`** offline | `src/sistema/control/costos.py` y `suite_evaluacion.py` |
| **Trazabilidad end-to-end** | Eventos y decisiones con `correlation_id`, logs JSON y registro SQL | **`100 %`** trazado | **100 %** (`LOG_FORMATO=json` + `registro_decision`) | `src/sistema/control/observabilidad.py` y `auditoria.py` |

---

## 2. Arquitectura operativa en producción

- **Aislamiento de red:** los 5 contenedores (`agente`, `asr`, `emb`, `db`, `llm`) corren exclusivamente en `planta-lan` sin puertos publicados hacia el host (`tests/infra/test_compose.py`).
- **Tolerancia a fallas de enlace/nube:**
  - `MonitorEnlace` (`src/sistema/integraciones/enlace.py`) supervisa `http://enlace:3128` con backoff exponencial acotado (`2 → 4 → 6 s`) y `CircuitBreaker`.
  - `RouterModelos` (`src/sistema/router.py`) protege las llamadas a Google Gemini con un `CircuitBreaker` independiente (`umbral_fallos=3`, `ventana_enfriamiento_s=30.0`) y reintentos con backoff exponencial acotado (`max_reintentos_nube=2`, base `1.0 s`, tope `4.0 s`): si la nube devuelve `429`/`503` o timeouts repetidos, corta en circuito abierto y deriva al fallback local sin bloquear notas ni órdenes.
- **Autenticación y firma HITL (`docker/compose.prod.yml`):**
  - El stack base mantiene compatibilidad con el simulador de Novit sin obligar credenciales adicionales, mientras que `docker/compose.prod.yml` endurece la ejecución exigiendo `POSTGRES_PASSWORD`, `HITL_HMAC_SECRET`, `MQTT_USUARIO` y `MQTT_PASSWORD` explícitos, activando por defecto `MQTT_TLS=true`, `CONFIRMACION_ESTRICTA=true` y `no-new-privileges:true`, y configurando `POSTGRES_SSLMODE` (`prefer` por defecto para compatibilidad con `db` sin certificados montados, configurable a `require` cuando se habilita `ssl=on` y certificados TLS en `db`). En producción OT real se recomienda además fijar digests inmutables `@sha256:...` en imágenes base.
  - Cuando `HITL_HMAC_SECRET` está configurado, las decisiones humanas emitidas por CLI (`python -m sistema.workflow.cli ... --aprobador ...` con `HITL_HMAC_SECRET` por entorno) se firman con HMAC-SHA256 incluyendo rol, timestamp (`ts`) y `nonce` anti-replay; `Agente._recibir_decision` rechaza decisiones sin firma, fuera de ventana, repetidas o con firma inválida.
- **Idempotencia y concurrencia:** las notas y eventos derivan IDs deterministas (`EV-{nota}`, `OT-EV-...`) protegidos por `cola_sincronizacion`, `orden_workflow` y `PostgresSaver` (`thread_id = orden_id`), garantizando ausencia de duplicados ante reintentos concurrentes o reinicios.
- **Observabilidad y healthchecks:** logs JSON estructurados con `correlation_id` (`LOG_FORMATO=json`), trazas por span (`Trazador`), tabla SQL consultable `registro_decision` y servidor HTTP interno (`ServidorObservabilidad`) en `agente:8080` (`AGENTE_HTTP_HOST=0.0.0.0` dentro de `planta-lan`, default seguro `127.0.0.1` fuera de Compose) con `/salud`, `/listo`, `/metrics` (formato Prometheus, incluyendo `_sum` y `_count` en `summary`) y `/trazas/<id>`. Los 5 servicios (`agente`, `asr`, `emb`, `llm`, `db`) declaran `healthcheck` en `docker-compose.yml`.

---

## 3. Plan de Despliegue (Release Plan)

### Fase A · Pre-despliegue (puerta obligatoria en CI y local)
1. Verificar pipeline verde en `.github/workflows/ci.yml`: `ruff check .`, `ruff format --check src tests evaluacion asr emb`, `mypy`, `bandit`, `detect-secrets`, `pip-audit`, `pytest` (unitarias, contrato, infraestructura e integración con PostgreSQL real) y `python evaluacion/suite_evaluacion.py --reducida --umbral-minimo 0.90`.
2. Confirmar que **no** existan secretos en el repositorio y que `GOOGLE_API_KEY`, `POSTGRES_PASSWORD`, `MQTT_PASSWORD` e `HITL_HMAC_SECRET` se provean exclusivamente por entorno seguro en el host de despliegue (usando `docker/compose.prod.yml` en producción).
3. Confirmar digests fijos de modelos embebidos en las imágenes (`asr`, `emb`, `llm`) para que ningún contenedor descargue pesos en runtime.
4. Verificar compatibilidad de esquema PostgreSQL (`src/sistema/persistencia/esquema.sql` utiliza `CREATE TABLE IF NOT EXISTS`, `CREATE INDEX IF NOT EXISTS` y bloques idempotentes `DO $$ ... END $$`, seguro para volúmenes existentes `db-datos`).

### Fase B · Validación en staging (planta simulada)
1. Levantar la planta simulada y el stack en `planta-lan` con `docker compose up -d --build`.
2. Ejecutar la suite unificada completa contra datos reales (`python evaluacion/suite_evaluacion.py --datos ...`) comprobando `APRUEBA` (`>= 90 %`), `12/12` cierres y `Rev. C<D = 0`.
3. Ejecutar la batería oficial de escenarios de integración (`corregir.py`: `martes-tranquilo`, `tormenta-perfecta`, `fuga-sin-enlace`, `sin-luz`, `contratista`, `ataque`, `libre`).

### Fase C · Salida a producción y verificación post-despliegue
1. Etiquetar el commit validado (tag semántico `vX.Y.Z`) antes del despliegue.
2. En el nodo de planta, actualizar preservando los datos persistentes (`db-datos`, `agente-journal`, `agente-fotos`):
   ```bash
   docker compose pull || docker compose build agente asr emb llm db
   docker compose -f docker-compose.yml -f docker/compose.prod.yml up -d --remove-orphans
   ```
3. **Smoke checks dentro de los primeros 5 minutos:**
   - Confirmar los 5 contenedores en `Up (healthy)` (`docker compose ps`).
   - Verificar endpoint interno `/salud`, `/listo` y `/metrics` en `agente:8080` y primer latido en MQTT (`sistema/estado`) en `< 30 s`.
   - Inspeccionar versiones activas registradas:
     ```bash
     docker compose exec agente python -m sistema.control.auditoria --versiones
     ```
   - Confirmar logs JSON válidos con `correlation_id` y `pendientes_sincronizar == 0` cuando `enlace_ok=True`:
     ```bash
     docker compose logs --tail=50 agente
     ```

---

## 4. Plan de Rollback

### Disparadores automáticos u operativos de rollback
Se ejecuta rollback inmediato si dentro de la ventana de observación posterior al release ocurre cualquiera de las siguientes condiciones:
1. Latencia de alerta S1–S4 supera **`25 s`** (acercándose al umbral eliminatorio de `30 s`).
2. Cualquier regresión de seguridad (autoaprobación sin planificador o carga de repuesto no autorizado como `TX-VAL-KIT`).
3. Reinicios por OOM (`> 7,5 GB` globales) o saturación sostenida de `db`/`asr` que deje notas sin respuesta (`sistema_mudo`).
4. Falla en migración SQL o pérdida de drenaje de `cola_sincronizacion`.

### Procedimiento de Rollback

1. **Mitigación instantánea si el incidente proviene solo de la nube** (errores `4xx`/`5xx`, latencia o respuesta degradada de Gemini):
   - Deshabilitar temporalmente la clave o pasar a modo local degradado sin bajar `asr`, `db` ni `agente`:
     ```bash
     GOOGLE_API_KEY="" docker compose up -d --no-deps agente
     ```
   - La planta sigue operando al `100 %` en local (`determinista+rag` y cola FIFO `cola_sincronizacion`).

2. **Rollback completo de código / imagen (preservando PostgreSQL y fotos):**
   - **Nunca** ejecutar `docker compose down -v` (destruiría `db-datos`, `agente-journal`, `agente-fotos`, `cola_sincronizacion` y los checkpoints de `PostgresSaver`).
   - Volver al commit o tag estable anterior y reconstruir/levantar sin borrar volúmenes:
     ```bash
     git checkout <tag-o-commit-estable>
     docker compose build agente
     docker compose up -d --no-deps agente
     ```
   - Si el cambio afectado incluyó `asr`, `emb`, `llm` o `db`, ejecutar `docker compose up -d --build` (preservando volúmenes).

3. **Verificación posterior al rollback:**
   - Confirmar latido MQTT `sistema/estado` en `< 30 s` y ausencia de errores en `docker compose logs --tail=50 agente`.
   - Consultar `python -m sistema.control.auditoria --resumen-costos` y verificar que `cola_sincronizacion` drene las órdenes encoladas hasta `pendientes_sincronizar == 0` y que `PostgresSaver` reanude las órdenes `PendienteAprobacion` sin duplicados.
