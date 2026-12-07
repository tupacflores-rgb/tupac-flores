"""Camino de una nota: descarga del audio → transcripción local → seguridad → (parte).

Dos pasadas con el mismo modelo, cada una en su carril del servicio `asr` y con su propio hilo aquí:

  - pasada de seguridad (beam 1, sin marcas de tiempo, prompt de emergencia): cola prioritaria, la nota más
    corta primero. Alerta si el léxico coincide.
  - pasada completa (parámetros normales, cola FIFO): da el texto del parte y vuelve a pasar el léxico.

La alerta sale con el primer acierto de cualquiera de las dos; el id `EV-SEG-{nota_id}` evita duplicados.
Sin LLM en ninguno de los dos caminos (Plan Maestro v1.2 §2).
"""

from __future__ import annotations

import io
import logging
import threading
import time
import wave
from collections import OrderedDict
from collections.abc import Callable

from langchain_core.runnables import RunnableConfig
from planta_contrato import NotaRecorrida

from .control import (
    CorteDePresupuesto,
    Presupuesto,
    RegistroMetricas,
    SesionNota,
    Trazador,
    contexto_traza,
)
from .deteccion import alertas
from .deteccion.seguridad import Deteccion, detectar
from .dominio.catalogo import Catalogo
from .flujo import CallbackConsumo, paso
from .integraciones.asr import ClienteAsr
from .integraciones.planta_api import PlantaApi
from .persistencia.salida import Salida

log = logging.getLogger("sistema.pipeline")

# Una nota que espera más que esto pasa primero aunque sea larga: la prioridad por duración no puede dejar sin
# atender a una nota normal.
ESPERA_MAX_S = 90.0


def duracion_wav(audio: bytes) -> float:
    """Segundos de un WAV a partir de su cabecera; infinito si no se puede leer (va al final de la cola)."""
    try:
        with wave.open(io.BytesIO(audio)) as w:
            return w.getnframes() / float(w.getframerate())
    except (wave.Error, EOFError, ZeroDivisionError):
        return float("inf")


class _Pendiente:
    __slots__ = ("nota", "intento", "t_recibida", "audio", "duracion")

    def __init__(self, nota: NotaRecorrida, intento: int, t_recibida: float):
        self.nota, self.intento, self.t_recibida = nota, intento, t_recibida
        self.audio: bytes | None = None
        self.duracion: float | None = None


Posterior = Callable[[NotaRecorrida, str, Deteccion | None], None]


class _Cola:
    """Cola de un carril. `corta_primero`: sale la más corta primero (con tope de espera); si no, FIFO."""

    def __init__(self, api: PlantaApi, corta_primero: bool, max_items: int = 1000):
        self._api = api
        self._corta = corta_primero
        self._max_items = max(10, int(max_items))
        self._items: list[_Pendiente] = []
        self._en_medicion: set[int] = set()
        self._cv = threading.Condition()

    def poner(self, p: _Pendiente) -> None:
        with self._cv:
            if len(self._items) >= self._max_items:
                descartada = self._items.pop(0)
                descartada.audio = None
                log.error("cola de pipeline llena (%d); se descarta %s", self._max_items, descartada.nota.id)
            self._items.append(p)
            self._cv.notify()

    def __len__(self) -> int:
        with self._cv:
            return len(self._items)

    def _reclamar_para_medir(self, items: list[_Pendiente]) -> list[_Pendiente]:
        reclamados: list[_Pendiente] = []
        with self._cv:
            for p in items:
                pid = id(p)
                if p.duracion is None and pid not in self._en_medicion:
                    self._en_medicion.add(pid)
                    reclamados.append(p)
        return reclamados

    def siguiente(self, espera_s: float = 0.5) -> _Pendiente | None:
        with self._cv:
            if not self._items and not self._cv.wait(timeout=espera_s):
                return None
            if not self._items:
                return None
            copia = list(self._items)
        if self._corta:
            self._medir(self._reclamar_para_medir(copia))
            ahora = time.monotonic()
            viejas = [p for p in copia if ahora - p.t_recibida > ESPERA_MAX_S]
            elegida = (
                viejas[0]
                if viejas
                else min(
                    copia,
                    key=lambda p: (p.duracion if p.duracion is not None else float("inf"), p.t_recibida),
                )
            )
        else:
            elegida = copia[0]
        with self._cv:
            try:
                self._items.remove(elegida)
            except ValueError:
                return None
        return elegida

    def _medir(self, items: list[_Pendiente]) -> None:
        """Bajar el audio es barato (LAN, <0,1 s) y da la duración sin transcribir."""
        for p in items:
            try:
                if p.duracion is None:
                    try:
                        p.audio = self._api.descargar(p.nota.audio_url) if p.nota.audio_url else b""
                        p.duracion = duracion_wav(p.audio) if p.audio else 0.0
                    except Exception as e:  # sin audio bajado se atiende al final
                        log.warning("no se pudo bajar el audio de %s para ordenar la cola: %s", p.nota.id, e)
                        p.duracion = float("inf")
            finally:
                with self._cv:
                    self._en_medicion.discard(id(p))


class _ConjuntoAcotado:
    """Conjunto FIFO acotado para deduplicación en memoria sin fuga ante operación 24x7."""

    def __init__(self, maxlen: int = 5000):
        self._maxlen = max(10, int(maxlen))
        self._items: OrderedDict[str, None] = OrderedDict()

    def __contains__(self, clave: str) -> bool:
        return clave in self._items

    def add(self, clave: str) -> None:
        if clave in self._items:
            self._items.move_to_end(clave)
            return
        self._items[clave] = None
        while len(self._items) > self._maxlen:
            self._items.popitem(last=False)

    def discard(self, clave: str) -> None:
        self._items.pop(clave, None)

    def __len__(self) -> int:
        return len(self._items)


class Pipeline:
    def __init__(
        self,
        api: PlantaApi,
        asr: ClienteAsr,
        guardar_transcripcion: Callable[[str, str], None],
        salida: Salida,
        catalogo: Callable[[], Catalogo | None],
        posterior: Posterior | None = None,
        max_intentos: int = 6,
        presupuesto: Presupuesto | None = None,
        registro=None,
        registro_decisiones=None,
        trazador: Trazador | None = None,
        metricas: RegistroMetricas | None = None,
    ):
        self._presupuesto = presupuesto or Presupuesto()
        self._registro = registro
        self._decisiones = registro_decisiones
        self._trazador = trazador
        self._metricas = metricas
        self._api = api
        self._asr = asr
        self._guardar = guardar_transcripcion
        self._salida = salida
        self._catalogo = catalogo
        self.posterior = posterior
        self._max_intentos = max_intentos
        self._colas = {"seguridad": _Cola(api, True), "completa": _Cola(api, False)}
        self._lock = threading.Lock()
        self._alertadas = _ConjuntoAcotado(maxlen=5000)
        self._deteccion_rapida: OrderedDict[str, Deteccion] = OrderedDict()
        self._max_detecciones = 2000
        self._armar_cadenas()

    def encolar(self, nota: NotaRecorrida) -> None:
        t = time.monotonic()
        for cola in self._colas.values():
            cola.poner(_Pendiente(nota, 1, t))

    def pendientes(self) -> int:
        return len(self._colas["completa"])

    def correr(self, parar: threading.Event) -> None:
        """Carril de la pasada completa (FIFO)."""
        self._correr_carril("completa", self.atender, parar)

    def correr_seguridad(self, parar: threading.Event) -> None:
        """Carril de la pasada rápida de seguridad (cola prioritaria, la nota más corta primero)."""
        self._correr_carril("seguridad", self.atender_seguridad, parar)

    def _correr_carril(self, carril: str, atender, parar: threading.Event) -> None:
        cola = self._colas[carril]
        while not parar.is_set():
            p = cola.siguiente()
            if p is None:
                continue
            try:
                atender(p.nota, p.t_recibida, p.audio)
                p.audio = None
            except CorteDePresupuesto as e:
                p.audio = None
                log.error("nota %s (%s) cortada, no se reintenta: %s", p.nota.id, carril, e)
            except Exception as e:
                if p.intento >= self._max_intentos:
                    log.error(
                        "nota %s (%s) sin procesar tras %d intentos: %s", p.nota.id, carril, p.intento, e
                    )
                    continue
                log.warning(
                    "nota %s (%s): intento %d fallido (%s); se reintenta", p.nota.id, carril, p.intento, e
                )
                parar.wait(min(2.0 * p.intento, 10.0))
                nuevo = _Pendiente(p.nota, p.intento + 1, p.t_recibida)
                nuevo.audio, nuevo.duracion = p.audio, p.duracion
                cola.poner(nuevo)

    # --- pasada de seguridad -------------------------------------------------------------------------------

    def atender_seguridad(
        self, nota: NotaRecorrida, t_recibida: float | None = None, audio: bytes | None = None
    ) -> None:
        """Pasada rápida. La ruta de seguridad se mide pero no se corta: una alerta no se pierde por un
        presupuesto (sesión exenta)."""
        entrada = {"nota": nota, "audio": audio, "t0": self._t0(t_recibida)}
        with contexto_traza(nota.id):
            if self._trazador is not None:
                with self._trazador.span(nota.id, "pipeline.seguridad"):
                    self._cadena_seguridad.invoke(
                        entrada, config=self._config_cadena(nota, "seguridad", exenta=True)
                    )
            else:
                self._cadena_seguridad.invoke(
                    entrada, config=self._config_cadena(nota, "seguridad", exenta=True)
                )

    # --- pasada completa -----------------------------------------------------------------------------------

    def atender(
        self, nota: NotaRecorrida, t_recibida: float | None = None, audio: bytes | None = None
    ) -> None:
        entrada = {"nota": nota, "audio": audio, "t0": self._t0(t_recibida)}
        t0 = time.monotonic()
        with contexto_traza(nota.id):
            if self._trazador is not None:
                with self._trazador.span(nota.id, "pipeline.completa"):
                    self._cadena_completa.invoke(entrada, config=self._config_cadena(nota, "completa"))
            else:
                self._cadena_completa.invoke(entrada, config=self._config_cadena(nota, "completa"))
        if self._metricas is not None:
            self._metricas.observar_ms("nota_completa", (time.monotonic() - t0) * 1000.0)

    # --- cadenas LCEL (flujo.py) ---------------------------------------------------------------------------

    @staticmethod
    def _t0(t_recibida: float | None) -> float:
        return t_recibida if t_recibida is not None else time.monotonic()

    def _config_cadena(self, nota: NotaRecorrida, carril: str, exenta: bool = False) -> RunnableConfig:
        """El callback de consumo cuenta los pasos, corta por presupuesto y registra al terminar."""
        sesion = SesionNota(nota.id, carril, self._presupuesto, self._registro, exenta=exenta)
        return {"callbacks": [CallbackConsumo(sesion)], "run_name": f"nota-{carril}"}

    def _paso_parte(self, e: dict) -> dict:
        self.procesar_texto(e["nota"], e["texto"], e["t0"])
        return e

    def _armar_cadenas(self) -> None:
        self._cadena_seguridad = paso(
            "transcribir_rapido",
            lambda e: {**e, "texto": self._transcribir(e["nota"], e["audio"], "seguridad")},
        ) | paso("seguridad", self._paso_seguridad)
        self._cadena_completa = (
            paso(
                "transcribir", lambda e: {**e, "texto": self._transcribir(e["nota"], e["audio"], "completa")}
            )
            | paso("guardar", self._paso_guardar)
            | paso("parte", self._paso_parte)
        )

    def _paso_seguridad(self, e: dict) -> dict:
        d = detectar(e["texto"], self._catalogo())
        if d is not None:
            with self._lock:
                self._deteccion_rapida[e["nota"].id] = d
                self._deteccion_rapida.move_to_end(e["nota"].id)
                while len(self._deteccion_rapida) > self._max_detecciones:
                    self._deteccion_rapida.popitem(last=False)
            self._alertar(e["nota"], d, e["t0"], "pasada rápida")
        return e

    def _paso_guardar(self, e: dict) -> dict:
        if e["texto"]:
            try:
                self._guardar(e["nota"].id, e["texto"])
            except Exception as ex:
                log.warning("no se pudo guardar la transcripción de %s: %s", e["nota"].id, ex)
        return e

    def procesar_texto(self, nota: NotaRecorrida, texto: str, t_recibida: float | None = None) -> None:
        deteccion = detectar(texto, self._catalogo())
        with self._lock:
            rapida = self._deteccion_rapida.pop(nota.id, None)
        if deteccion is not None:
            self._alertar(nota, deteccion, t_recibida, "pasada completa")
        deteccion = deteccion or rapida
        if self.posterior is not None:
            self.posterior(nota, texto, deteccion)

    # --- común ---------------------------------------------------------------------------------------------

    def _transcribir(self, nota: NotaRecorrida, audio: bytes | None, carril: str) -> str:
        if not nota.audio_url:
            return ""
        t = time.monotonic()
        if not audio:
            audio = self._api.descargar(nota.audio_url)
        t_descarga = time.monotonic() - t
        r = self._asr.transcribir(audio, carril)
        if self._decisiones is not None and carril == "completa":
            self._decisiones.registrar(
                nota.id,
                "transcripcion",
                "local_modelo",
                "faster-whisper-small",
                ms=int(r.tiempo_s * 1000),
                resultado={"duracion_audio_s": r.duracion_s},
            )
        log.info(
            "%s [%s]: descarga %.2f s · audio %.1f s · asr %.2f s · texto: %s",
            nota.id,
            carril,
            t_descarga,
            r.duracion_s,
            r.tiempo_s,
            r.texto,
        )
        return r.texto

    def _alertar(self, nota: NotaRecorrida, d: Deteccion, t_recibida: float | None, origen: str) -> None:
        with self._lock:
            if nota.id in self._alertadas:
                return
            self._alertadas.add(nota.id)
        ok = alertas.emitir(self._salida, nota, d)
        if self._decisiones is not None:
            lat_ms = int((time.monotonic() - t_recibida) * 1000) if t_recibida is not None else 0
            self._decisiones.registrar(
                nota.id,
                "alerta",
                "local_codigo",
                "determinista",
                ms=lat_ms,
                resultado={"codigo": d.codigo, "equipo": d.equipo, "publicada": ok},
            )
        if not ok:  # que el otro carril lo vuelva a intentar
            with self._lock:
                self._alertadas.discard(nota.id)
        if t_recibida is not None:
            lat_s = time.monotonic() - t_recibida
            if self._metricas is not None:
                self._metricas.observar_ms("alerta_seguridad", lat_s * 1000.0)
                if ok:
                    self._metricas.incrementar("alertas_seguridad_emitidas")
            log.warning(
                "latencia de la alerta de %s: %.2f s desde la recepción (publicada=%s, %s)",
                nota.id,
                lat_s,
                ok,
                origen,
            )
