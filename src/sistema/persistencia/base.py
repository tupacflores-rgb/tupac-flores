"""Acceso a PostgreSQL con pool de conexiones (`psycopg_pool`) y reintentos."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

import psycopg
from psycopg_pool import ConnectionPool

from .esquema import ESQUEMA

log = logging.getLogger("sistema.db")

TABLAS_REQUERIDAS = frozenset(
    {
        "nota",
        "respuesta",
        "dialogo",
        "mensaje_nota",
        "consumo",
        "foto",
        "salida",
        "habilita_secuencia",
        "habilita_orden",
        "orden_workflow",
        "cola_sincronizacion",
        "registro_decision",
    }
)


class Base:
    def __init__(self, url: str, *, min_pool: int = 1, max_pool: int = 5):
        self.url = url
        self.lista = threading.Event()
        self._min_pool = min_pool
        self._max_pool = max_pool
        self._pool_lock = threading.Lock()
        self._pool: ConnectionPool | None = None

    def _obtener_pool(self) -> ConnectionPool:
        with self._pool_lock:
            if self._pool is None:
                self._pool = ConnectionPool(
                    self.url,
                    min_size=self._min_pool,
                    max_size=self._max_pool,
                    kwargs={"autocommit": True, "connect_timeout": 3},
                    timeout=3.0,
                    reconnect_timeout=5.0,
                    check=ConnectionPool.check_connection,
                    open=True,
                )
            return self._pool

    def cerrar(self) -> None:
        with self._pool_lock:
            if self._pool is not None:
                self._pool.close()
                self._pool = None

    @contextmanager
    def conectar(self, statement_timeout_ms: int | None = None) -> Generator[psycopg.Connection, None, None]:
        pool = self._obtener_pool()
        with pool.connection(timeout=3.0) as con:
            if statement_timeout_ms:
                con.execute(f"SET statement_timeout = {int(statement_timeout_ms)}")
            try:
                yield con
            finally:
                if statement_timeout_ms and not con.closed:
                    try:
                        con.execute("SET statement_timeout = 0")
                    except psycopg.Error:
                        pass

    def ejecutar(
        self, sql: str, params: tuple | dict | None = None, timeout_ms: int | None = None
    ) -> list[tuple]:
        with self.conectar(timeout_ms) as con:
            cur = con.execute(sql, params)
            return cur.fetchall() if cur.description else []

    def setup(self) -> None:
        """Aplica y verifica el esquema antes de habilitar los workers de la aplicación."""
        with self.conectar() as con:
            con.execute(ESQUEMA, prepare=False)
            filas = con.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = current_schema() AND table_name = ANY(%s)",
                (sorted(TABLAS_REQUERIDAS),),
            ).fetchall()
        existentes = {nombre for (nombre,) in filas}
        faltantes = TABLAS_REQUERIDAS - existentes
        if faltantes:
            raise RuntimeError(f"El esquema de PostgreSQL quedó incompleto: {', '.join(sorted(faltantes))}")

    def asignar_numero_habilita(self, orden_id: str, anio: int) -> str:
        """Asigna una Habilita anual e idempotente por orden."""
        if not isinstance(orden_id, str) or not orden_id.strip():
            raise ValueError("orden_id no puede estar vacío")
        if type(anio) is not int or not 1000 <= anio <= 9999:
            raise ValueError("anio debe ser un entero de cuatro dígitos")

        with self.conectar() as con:
            with con.transaction():
                con.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (orden_id,),
                )
                existente = con.execute(
                    "SELECT numero FROM habilita_orden WHERE orden_id = %s",
                    (orden_id,),
                ).fetchone()
                if existente:
                    return existente[0]

                fila = con.execute(
                    "INSERT INTO habilita_secuencia (anio, ultimo) VALUES (%s, 1) "
                    "ON CONFLICT (anio) DO UPDATE SET ultimo = habilita_secuencia.ultimo + 1 "
                    "WHERE habilita_secuencia.ultimo < 9999 "
                    "RETURNING ultimo",
                    (anio,),
                ).fetchone()
                if fila is None:
                    raise OverflowError(f"La secuencia de Habilitas para {anio} excedió cuatro dígitos")
                secuencia = fila[0]
                if secuencia > 9999:
                    raise OverflowError(f"La secuencia de Habilitas para {anio} excedió cuatro dígitos")

                numero = f"HAB-{anio}-{secuencia:04d}"
                con.execute(
                    "INSERT INTO habilita_orden (orden_id, anio, secuencia, numero) VALUES (%s, %s, %s, %s)",
                    (orden_id, anio, secuencia, numero),
                )
                return numero

    def iniciar(self, parar: threading.Event, reintento_s: float = 1.0) -> None:
        """Aplica el esquema. Reintenta hasta que la base responda (puede arrancar después del agente)."""
        while not parar.is_set():
            try:
                self.setup()
                self.lista.set()
                log.info("base lista")
                return
            except psycopg.Error as e:
                log.warning("base no disponible todavía: %s", str(e).strip().splitlines()[0] if str(e) else e)
                parar.wait(reintento_s)

    # -- notas --------------------------------------------------------------------------------------

    def registrar_nota(
        self, nota_id: str, ts: datetime, recorrida_id: str | None, audio_url: str | None, fotos: list[str]
    ) -> bool:
        """Guarda la nota. Devuelve False si ya estaba (entrega repetida del broker)."""
        filas = self.ejecutar(
            "INSERT INTO nota (nota_id, ts, recorrida_id, audio_url, fotos) VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT (nota_id) DO NOTHING RETURNING nota_id",
            (nota_id, ts, recorrida_id, audio_url, json.dumps(fotos)),
        )
        return bool(filas)

    # -- cola de salida (protocolo intención -> publicación -> marca) --------------------------------

    def encolar_salida(self, id_: str, topico: str, payload: dict, timeout_ms: int | None = None) -> bool:
        """Registra la intención de publicar. Devuelve False si el id ya existía."""
        filas = self.ejecutar(
            "INSERT INTO salida (id, topico, payload) VALUES (%s, %s, %s::jsonb) "
            "ON CONFLICT (id) DO NOTHING RETURNING id",
            (id_, topico, json.dumps(payload, ensure_ascii=False)),
            timeout_ms,
        )
        return bool(filas)

    def estado_salida(self, id_: str, timeout_ms: int | None = None) -> str | None:
        filas = self.ejecutar("SELECT estado FROM salida WHERE id = %s", (id_,), timeout_ms)
        return filas[0][0] if filas else None

    def marcar_publicada(self, id_: str, timeout_ms: int | None = None) -> None:
        self.ejecutar(
            "UPDATE salida SET estado = 'publicada', publicado = now() WHERE id = %s", (id_,), timeout_ms
        )

    def marcar_invalida(self, id_: str, timeout_ms: int | None = None) -> None:
        self.ejecutar("UPDATE salida SET estado = 'invalida' WHERE id = %s", (id_,), timeout_ms)

    def salidas_pendientes(self, limite: int = 50) -> list[tuple[str, str, dict]]:
        filas = self.ejecutar(
            "SELECT id, topico, payload FROM salida WHERE estado = 'a_publicar' ORDER BY creado LIMIT %s",
            (limite,),
        )
        return [(i, t, p) for i, t, p in filas]

    def guardar_transcripcion(self, nota_id: str, texto: str) -> None:
        self.ejecutar(
            "UPDATE nota SET transcripcion = %s, estado = 'transcripta' WHERE nota_id = %s", (texto, nota_id)
        )

    # -- diálogo -------------------------------------------------------------------------------------

    def guardar_dialogo(self, nota_id: str, estado: dict) -> None:
        self.ejecutar(
            "INSERT INTO dialogo (nota_id, estado) VALUES (%s, %s::jsonb) "
            "ON CONFLICT (nota_id) DO UPDATE SET estado = EXCLUDED.estado, actualizado = now()",
            (nota_id, json.dumps(estado, ensure_ascii=False, default=str)),
        )

    def cargar_dialogo(self, nota_id: str) -> dict | None:
        filas = self.ejecutar("SELECT estado FROM dialogo WHERE nota_id = %s", (nota_id,))
        return filas[0][0] if filas else None

    def registrar_mensaje(self, mensaje_id: str, nota_id: str) -> None:
        self.ejecutar(
            "INSERT INTO mensaje_nota (mensaje_id, nota_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (mensaje_id, nota_id),
        )

    def nota_de_mensaje(self, mensaje_id: str) -> str | None:
        filas = self.ejecutar("SELECT nota_id FROM mensaje_nota WHERE mensaje_id = %s", (mensaje_id,))
        return filas[0][0] if filas else None

    def registrar_respuesta(self, resp_id: str, mensaje_id: str, ts: datetime, texto: str) -> bool:
        filas = self.ejecutar(
            "INSERT INTO respuesta (id, mensaje_id, ts, texto) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (id) DO NOTHING RETURNING id",
            (resp_id, mensaje_id, ts, texto),
        )
        return bool(filas)

    # -- fotos -----------------------------------------------------------------------------------

    def guardar_foto(
        self, url: str, nota_id: str, estado: str, sha256: str | None, ruta: str | None, tamano: int | None,
        intentos: int, error: str | None,
    ) -> None:  # fmt: skip
        self.ejecutar(
            "INSERT INTO foto (url, nota_id, estado, sha256, ruta, bytes, intentos, ultimo_error) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT (url) DO UPDATE SET estado = EXCLUDED.estado, sha256 = EXCLUDED.sha256, "
            "ruta = EXCLUDED.ruta, bytes = EXCLUDED.bytes, intentos = EXCLUDED.intentos, "
            "ultimo_error = EXCLUDED.ultimo_error, actualizado = now()",
            (url, nota_id, estado, sha256, ruta, tamano, intentos, error),
        )

    def fotos_pendientes(self, limite: int = 200) -> list[tuple[str, str]]:
        filas = self.ejecutar(
            "SELECT url, nota_id FROM foto WHERE estado <> 'descargada' ORDER BY creado LIMIT %s", (limite,)
        )
        return [(u, n) for u, n in filas]

    def foto_por_url(self, url: str) -> tuple | None:
        filas = self.ejecutar("SELECT estado, sha256, ruta, bytes FROM foto WHERE url = %s", (url,))
        return filas[0] if filas else None

    # -- órdenes de trabajo -------------------------------------------------------------------------

    def orden_abierta_igual(
        self, equipo: str, tareas: list[str], excluir_orden_id: str | None = None
    ) -> str | None:
        """Devuelve el id de una orden abierta equivalente, si ya existe otra en curso."""
        tareas_canonicas = json.dumps(sorted(tareas), ensure_ascii=False)
        filas = self.ejecutar(
            "SELECT orden_id FROM orden_workflow "
            "WHERE equipo = %s AND tareas = %s::jsonb "
            "AND estado NOT IN ('Rechazada', 'Cerrada', 'Certificada') "
            "AND (%s::text IS NULL OR orden_id <> %s::text) "
            "ORDER BY actualizado ASC LIMIT 1",
            (equipo, tareas_canonicas, excluir_orden_id, excluir_orden_id),
        )
        return filas[0][0] if filas else None

    def registrar_estado_orden(self, orden_id: str, equipo: str, tareas: list[str], estado: str) -> None:
        """Persiste el estado actual de una orden para evitar duplicados abiertos."""
        tareas_canonicas = json.dumps(sorted(tareas), ensure_ascii=False)
        self.ejecutar(
            "INSERT INTO orden_workflow (orden_id, equipo, tareas, estado) "
            "VALUES (%s, %s, %s::jsonb, %s) "
            "ON CONFLICT (orden_id) DO UPDATE SET "
            "equipo = EXCLUDED.equipo, tareas = EXCLUDED.tareas, "
            "estado = EXCLUDED.estado, actualizado = now()",
            (orden_id, equipo, tareas_canonicas, estado),
        )

    # -- consumo y retención (V6) --------------------------------------------------------------------

    def registrar_consumo(self, c: dict) -> None:
        self.ejecutar(
            "INSERT INTO consumo (nota_id, carril, pasos, tokens_in, tokens_out, ms, corte) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (c["nota_id"], c["carril"], c["pasos"], c["tokens_in"], c["tokens_out"], c["ms"], c["corte"]),
        )

    # -- cola de sincronización FIFO (Entrega 3) ----------------------------------------------------

    def encolar_sincronizacion(self, clave: str, tipo: str, payload: dict | None = None) -> bool:
        """Agrega un elemento a la cola FIFO si la clave de idempotencia no existe."""
        filas = self.ejecutar(
            "INSERT INTO cola_sincronizacion (clave_idempotencia, tipo, payload) "
            "VALUES (%s, %s, %s::jsonb) "
            "ON CONFLICT (clave_idempotencia) DO NOTHING RETURNING id",
            (clave, tipo, json.dumps(payload or {}, ensure_ascii=False, default=str)),
        )
        return bool(filas)

    def pendientes_sincronizacion(self, limite: int = 100) -> list[dict]:
        """Devuelve los elementos pendientes en estricto orden FIFO."""
        filas = self.ejecutar(
            "SELECT id, clave_idempotencia, tipo, payload, intentos "
            "FROM cola_sincronizacion WHERE estado = 'pendiente' "
            "ORDER BY id ASC LIMIT %s",
            (limite,),
        )
        salida: list[dict] = []
        for item_id, clave, tipo, payload, intentos in filas:
            datos = json.loads(payload) if isinstance(payload, str) else (payload or {})
            salida.append(
                {
                    "id": int(item_id),
                    "clave": str(clave),
                    "tipo": str(tipo),
                    "payload": datos,
                    "intentos": int(intentos),
                }
            )
        return salida

    def contar_pendientes_sincronizacion(self) -> int:
        filas = self.ejecutar("SELECT COUNT(*) FROM cola_sincronizacion WHERE estado = 'pendiente'")
        return int(filas[0][0]) if filas else 0

    def marcar_sincronizada(self, item_id: int) -> None:
        self.ejecutar(
            "UPDATE cola_sincronizacion SET estado = 'sincronizada', sincronizado = now() WHERE id = %s",
            (item_id,),
        )

    def registrar_error_sincronizacion(self, item_id: int, error: str) -> None:
        self.ejecutar(
            "UPDATE cola_sincronizacion SET intentos = intentos + 1, ultimo_error = %s WHERE id = %s",
            (error[:500], item_id),
        )

    def marcar_sincronizacion_fallida(self, item_id: int, error: str) -> None:
        self.ejecutar(
            "UPDATE cola_sincronizacion SET estado = 'fallida', intentos = intentos + 1, "
            "ultimo_error = %s WHERE id = %s",
            (error[:500], item_id),
        )

    # -- registro de decisiones (Entrega 3) ---------------------------------------------------------

    def registrar_decision(self, d: dict) -> None:
        self.ejecutar(
            "INSERT INTO registro_decision "
            "(correlation_id, tarea, destino, modelo, tools, tokens_in, tokens_out, "
            "tokens_cached, costo_usd, ms, cache_hit, resultado) "
            "VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s::jsonb)",
            (
                str(d["correlation_id"]),
                str(d["tarea"]),
                str(d["destino"]),
                str(d["modelo"]),
                json.dumps(d.get("tools", []), ensure_ascii=False, default=str),
                int(d.get("tokens_in", 0)),
                int(d.get("tokens_out", 0)),
                int(d.get("tokens_cached", 0)),
                float(d.get("costo_usd", 0.0)),
                int(d.get("ms", 0)),
                bool(d.get("cache_hit", False)),
                json.dumps(d.get("resultado", {}), ensure_ascii=False, default=str),
            ),
        )

    def consultar_decisiones(
        self,
        correlation_id: str | None = None,
        tarea: str | None = None,
        limite: int = 100,
    ) -> list[dict]:
        filas = self.ejecutar(
            "SELECT id, ts, correlation_id, tarea, destino, modelo, tools, "
            "tokens_in, tokens_out, tokens_cached, costo_usd, ms, cache_hit, resultado "
            "FROM registro_decision "
            "WHERE (%s::text IS NULL OR correlation_id = %s) "
            "AND (%s::text IS NULL OR tarea = %s) "
            "ORDER BY id DESC LIMIT %s",
            (correlation_id, correlation_id, tarea, tarea, limite),
        )
        salida: list[dict] = []
        for fila in filas:
            tools = json.loads(fila[6]) if isinstance(fila[6], str) else (fila[6] or [])
            resultado = json.loads(fila[13]) if isinstance(fila[13], str) else (fila[13] or {})
            salida.append(
                {
                    "id": int(fila[0]),
                    "ts": fila[1].isoformat() if hasattr(fila[1], "isoformat") else str(fila[1]),
                    "correlation_id": str(fila[2]),
                    "tarea": str(fila[3]),
                    "destino": str(fila[4]),
                    "modelo": str(fila[5]),
                    "tools": tools,
                    "tokens_in": int(fila[7]),
                    "tokens_out": int(fila[8]),
                    "tokens_cached": int(fila[9]),
                    "costo_usd": float(fila[10]),
                    "ms": int(fila[11]),
                    "cache_hit": bool(fila[12]),
                    "resultado": resultado,
                }
            )
        return salida

    def resumen_costos_decisiones(self) -> dict:
        filas = self.ejecutar(
            "SELECT tarea, modelo, COUNT(*), COALESCE(SUM(tokens_in), 0), "
            "COALESCE(SUM(tokens_out), 0), COALESCE(SUM(tokens_cached), 0), "
            "COALESCE(SUM(costo_usd), 0), "
            "SUM(CASE WHEN cache_hit THEN 1 ELSE 0 END) "
            "FROM registro_decision GROUP BY tarea, modelo ORDER BY tarea, modelo"
        )
        grupos: list[dict[str, Any]] = [
            {
                "tarea": str(t),
                "modelo": str(m),
                "llamadas": int(n),
                "tokens_in": int(tin),
                "tokens_out": int(tout),
                "tokens_cached": int(tcached),
                "costo_usd": float(costo),
                "cache_hits": int(hits),
            }
            for t, m, n, tin, tout, tcached, costo, hits in filas
        ]
        return {
            "llamadas": sum(int(g["llamadas"]) for g in grupos),
            "tokens_in": sum(int(g["tokens_in"]) for g in grupos),
            "tokens_out": sum(int(g["tokens_out"]) for g in grupos),
            "tokens_cached": sum(int(g["tokens_cached"]) for g in grupos),
            "costo_usd": round(sum([float(g["costo_usd"]) for g in grupos]), 8),
            "cache_hits": sum(int(g["cache_hits"]) for g in grupos),
            "por_tarea_modelo": grupos,
        }

    def purgar(
        self,
        horas_dialogo_cerrado: int = 24,
        horas_dialogo_abandonado: int = 72,
        dias_dedup: int = 7,
        dias_consumo: int = 30,
    ) -> dict[str, int]:
        """Política de memoria (docs/memoria.md). Devuelve cuántas filas se borraron por tabla.

        - dialogo: un parte cerrado (confirmado, pendiente de validación, sin filas) se olvida a las 24 h;
          uno que nunca se cerró (borrador o pregunta sin respuesta), a las 72 h.
        - nota, mensaje_nota y respuesta: 7 días, que cubre las reentregas del broker (deduplicación).
        - salida y cola_sincronizacion: lo ya publicado/sincronizado, 7 días; lo pendiente NO se borra nunca.
        - consumo y registro_decision: 30 días.
        """

        def borrar(sql: str, params: tuple = ()) -> int:
            with self.conectar() as con:
                cur = con.execute(sql, params)
                return max(0, int(cur.rowcount or 0))

        cerrados = ("confirmado", "pendiente_validacion", "sin_filas")
        return {
            "dialogo_cerrado": borrar(
                "DELETE FROM dialogo WHERE estado->>'estado' = ANY(%s) "
                "AND actualizado < now() - make_interval(hours => %s)",
                (list(cerrados), horas_dialogo_cerrado),
            ),
            "dialogo_abandonado": borrar(
                "DELETE FROM dialogo WHERE actualizado < now() - make_interval(hours => %s)",
                (horas_dialogo_abandonado,),
            ),
            "mensaje_nota": borrar(
                "DELETE FROM mensaje_nota WHERE creado < now() - make_interval(days => %s) "
                "AND nota_id NOT IN (SELECT nota_id FROM dialogo)",
                (dias_dedup,),
            ),
            "respuesta": borrar(
                "DELETE FROM respuesta WHERE recibida_en < now() - make_interval(days => %s)", (dias_dedup,)
            ),
            "nota": borrar(
                "DELETE FROM nota WHERE recibida_en < now() - make_interval(days => %s) "
                "AND nota_id NOT IN (SELECT nota_id FROM dialogo)",
                (dias_dedup,),
            ),
            "salida": borrar(
                "DELETE FROM salida WHERE "
                "(estado = 'publicada' AND publicado < now() - make_interval(days => %s)) "
                "OR (estado = 'invalida' AND creado < now() - make_interval(days => %s))",
                (dias_dedup, dias_dedup),
            ),
            "cola_sincronizacion": borrar(
                "DELETE FROM cola_sincronizacion WHERE estado = 'sincronizada' "
                "AND sincronizado < now() - make_interval(days => %s)",
                (dias_dedup,),
            ),
            "foto": borrar(
                "DELETE FROM foto WHERE estado = 'descargada' "
                "AND actualizado < now() - make_interval(days => %s)",
                (dias_dedup,),
            ),
            "consumo": borrar(
                "DELETE FROM consumo WHERE ts < now() - make_interval(days => %s)", (dias_consumo,)
            ),
            "registro_decision": borrar(
                "DELETE FROM registro_decision WHERE ts < now() - make_interval(days => %s)",
                (dias_consumo,),
            ),
        }
