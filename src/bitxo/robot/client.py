"""Cliente seguro de control para Anki Cozmo 1.0 sobre PyCozmo."""

from __future__ import annotations

import io
import logging
import math
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np

from bitxo.db.repositories import InteractionLogRepository, SettingsRepository
from bitxo.i18n import Translator
from bitxo.robot.audio import (
    COZMO_AUDIO_FRAME_PERIOD_S,
    AudioUnavailableError,
    CozmoAudioEngine,
    load_wav_to_cozmo_frames,
)
from bitxo.robot.lights import (
    BACKPACK_LIGHT_PRESETS,
    BackpackLightSpec,
    build_custom_light_spec,
    get_backpack_preset,
)
from bitxo.robot.oled import OledExpressionEngine, frame_to_pil_image
from bitxo.robot.safety import (
    CalibrationOutcome,
    CliffSafetyGuardian,
    DriveValidation,
    ReflexActionType,
    ReflexDirective,
    SafetyVerdict,
)
from bitxo.robot.telemetry import (
    BatteryAssessment,
    RobotTelemetry,
    assess_battery,
    telemetry_from_pycozmo_packet,
)

LOGGER = logging.getLogger(__name__)


class RobotConnectionError(RuntimeError):
    """Error explícito al conectar o comunicarse con Cozmo."""


class RobotTransport(Protocol):
    """Interfaz desacoplada de transporte hacia Cozmo (PyCozmo real o doble de pruebas)."""

    def connect(
        self,
        on_telemetry: Callable[[RobotTelemetry], None],
        on_camera_frame: Callable[[Any], None] | None = None,
    ) -> None: ...

    def disconnect(self) -> None: ...

    def drive_wheels(
        self, lwheel_speed: float, rwheel_speed: float, duration: float | None = None
    ) -> None: ...

    def stop_all_motors(self) -> None: ...

    def set_head_angle(self, angle_rad: float) -> None: ...

    def set_lift_height(self, height_mm: float) -> None: ...

    def set_head_light(self, enable: bool) -> None: ...

    def enable_camera(self, enable: bool, color: bool = False) -> None: ...

    def display_frame(self, frame_128x32: np.ndarray) -> None: ...

    def play_audio(self, wav_path: str) -> None: ...

    def set_volume(self, level_u16: int) -> None: ...

    def play_audio_frames(self, frames: list[bytes]) -> None: ...

    def set_backpack_light(self, spec: BackpackLightSpec) -> None: ...


class PyCozmoTransport:
    """Adaptador real sobre PyCozmo para comunicarse con Cozmo 1.0 vía Wi-Fi."""

    def __init__(
        self,
        *,
        timeout_s: float = 10.0,
        active_cliff_channels: tuple[int, ...] = (0,),
    ) -> None:
        self._timeout_s = timeout_s
        self._active_cliff_channels = tuple(int(c) for c in active_cliff_channels)
        self._cli: Any = None
        self._pycozmo: Any = None
        self._send_lock = threading.RLock()
        self._rle_lock = threading.Lock()
        self._rle_cache: OrderedDict[bytes, bytes] = OrderedDict()
        self._rle_cache_max = 64
        self._last_rle_buf: bytes | None = None
        self._audio_lock = threading.Lock()
        self._audio_cancel = threading.Event()
        self._drive_cancel = threading.Event()
        self._on_disconnect: Callable[[str], None] | None = None
        self._on_button: Callable[[bool], None] | None = None

    def set_disconnect_handler(self, callback: Callable[[str], None] | None) -> None:
        self._on_disconnect = callback

    def set_button_handler(self, callback: Callable[[bool], None] | None) -> None:
        self._on_button = callback

    @staticmethod
    def _apply_pycozmo_protocol_fixes(cli: Any, *, safe_payload_limit: int = 480) -> None:
        """Corrige 3 bugs reales de PyCozmo 0.9.0 sobre Wi-Fi ESP8266 (MTU 576):

        1. Bug de ACK duplicado en SendThread.ack(): PyCozmo reseteaba last_ack_time en
           cada RobotState (33 Hz) aunque el ACK fuera duplicado y un paquete siguiera
           perdido en SendWindow. Así nunca retransmitía paquetes perdidos hasta llenar
           la ventana (62) y provocar COZMO 01.
        2. MTU 576 + off-by-one en SendThread._send_packets(): acota cada trama a 480 B
           (cero fragmentación IP) y pasa prev_seq real al dividir tramas.
        3. Ping fuera de banda: envía Ping directo sin quedar bloqueado si SendWindow llena.
        """
        conn = getattr(cli, "conn", None)
        send_thread = getattr(conn, "send_thread", None)
        if send_thread is None or not hasattr(send_thread, "_send_frame"):
            return

        # Fix 1: _send_packets con límite MTU seguro y prev_seq correcto.
        def _safe_send_packets(pkts: list[tuple[int, Any]], last_ack: int) -> None:
            to_frame: list[Any] = []
            frame_len = 0
            first_seq: int | None = None
            prev_seq: int | None = None
            for seq, pkt in pkts:
                pktlen = 4 + len(pkt)
                if to_frame and (frame_len + pktlen >= safe_payload_limit):
                    send_thread._send_frame(to_frame, first_seq, prev_seq, last_ack)
                    to_frame = []
                    frame_len = 0
                    first_seq = None
                if first_seq is None:
                    first_seq = seq
                frame_len += pktlen
                to_frame.append(pkt)
                prev_seq = seq
            if to_frame:
                send_thread._send_frame(to_frame, first_seq, prev_seq, last_ack)

        send_thread._send_packets = _safe_send_packets

        # Fix 2: ack() solo resetea last_ack_time si la ventana realmente avanzó o quedó vacía.
        window = getattr(send_thread, "window", None)
        lock = getattr(send_thread, "lock", None)
        if window is not None and lock is not None:
            def _fixed_ack(seq: int, last_ack: int) -> None:
                now = time.perf_counter()
                with lock:
                    before_expected = window.expected_seq
                    window.acknowledge(seq)
                    send_thread.last_ack = last_ack
                    is_empty = window.expected_seq == window.next_seq
                    if window.expected_seq != before_expected or is_empty or send_thread.last_ack_time == 0:
                        send_thread.last_ack_time = now

            send_thread.ack = _fixed_ack

            # Fix 3: ACK_TIMEOUT tolerante a jitter Wi-Fi (0,25 s) y retransmisión acotada
            # (máx. 4 paquetes/ciclo) para evitar tormentas UDP sobre el ESP8266 de Cozmo.
            send_thread.ACK_TIMEOUT = 0.25

            def _bounded_resend_messages() -> list[tuple[int, Any]]:
                with lock:
                    pkts = window.get()
                    last_ack_time = send_thread.last_ack_time
                    timeout_s = float(getattr(send_thread, "ACK_TIMEOUT", 0.25))
                    if pkts and last_ack_time and (time.perf_counter() - last_ack_time) > timeout_s:
                        send_thread.last_ack_time = time.perf_counter()
                        return pkts[:4]
                return []

            send_thread._resend_messages = _bounded_resend_messages

        # Fix 3: Ping siempre sale inmediato sin quedar atrapado detrás de SendWindow llena,
        # pero NUNCA después de Disconnect (en Cozmo enviar paquetes tras Disconnect puede
        # provocar reboot o reversión a firmware FACTORY).
        if conn is not None and hasattr(send_thread, "_send_ping") and hasattr(conn, "_send_ping"):
            orig_conn = conn

            def _oob_send_ping() -> None:
                try:
                    if (
                        getattr(send_thread, "disconnected", False)
                        or getattr(send_thread, "stop_flag", False)
                        or getattr(orig_conn, "state", None) != getattr(orig_conn, "CONNECTED", None)
                    ):
                        return
                    import pycozmo as _pc

                    pkt = _pc.protocol_encoder.Ping(
                        time_sent_ms=time.perf_counter(),
                        counter=orig_conn.ping_counter,
                        last=0,
                        unknown=0,
                    )
                    orig_conn.ping_counter += 1
                    if hasattr(send_thread, "outgoing_packets"):
                        send_thread.outgoing_packets += 1
                    send_thread._send_ping(pkt)
                except Exception:
                    pass

            orig_conn._send_ping = _oob_send_ping

    # Alias de compatibilidad para pruebas existentes.
    _apply_pycozmo_mtu_and_seq_fix = _apply_pycozmo_protocol_fixes

    def connect(
        self,
        on_telemetry: Callable[[RobotTelemetry], None],
        on_camera_frame: Callable[[Any], None] | None = None,
    ) -> None:
        try:
            import pycozmo
        except ImportError as exc:
            raise RobotConnectionError(
                "El paquete 'pycozmo' no está instalado en este entorno."
            ) from exc

        self._pycozmo = pycozmo
        self._drive_cancel.clear()
        # enable_animations=False desactiva el bucle interno de PyCozmo que spamea
        # 60 paquetes/s (OutputSilence + DisplayImage) y llena SendWindow(62) en ~4 s.
        # Las caras OLED se envían directo por DisplayImage + refresco suave cada 15 s.
        cli = pycozmo.Client(enable_animations=False, enable_procedural_face=False)
        self._apply_pycozmo_mtu_and_seq_fix(cli, safe_payload_limit=480)
        try:
            cli.start()
            # Reintenta el paquete UDP RESET cada 1,5 s hasta el timeout total para tolerar pérdida Wi-Fi.
            deadline = time.monotonic() + max(1.5, float(self._timeout_s))
            connected_ok = False
            last_exc: Exception | None = None
            while time.monotonic() < deadline:
                remaining = max(0.3, min(1.5, deadline - time.monotonic()))
                cli.connect()
                try:
                    cli.wait_for_robot(timeout=remaining)
                    connected_ok = True
                    break
                except Exception as exc:
                    last_exc = exc
            if not connected_ok:
                raise last_exc or TimeoutError("Failed to connect to Cozmo.")
            # Nota: Client._initialize_robot() ya arranca AnimationController y envía
            # EnableAnimationState() una sola vez; no duplicarlo evita engine_init.refused.
        except Exception as exc:
            try:
                cli.disconnect()
                cli.stop()
            except Exception:
                pass
            raise RobotConnectionError(f"Fallo al conectar con Cozmo vía Wi-Fi: {exc}") from exc

        def _handle_state(_client: Any, pkt: Any) -> None:
            try:
                telemetry = telemetry_from_pycozmo_packet(
                    pkt, active_cliff_channels=self._active_cliff_channels
                )
                on_telemetry(telemetry)
            except Exception as exc:
                LOGGER.exception("Error procesando paquete RobotState: %s", exc)

        cli.add_handler(pycozmo.protocol_encoder.RobotState, _handle_state)

        button_cls = getattr(pycozmo.protocol_encoder, "ButtonPressed", None)
        if button_cls is not None:
            def _handle_button(_client: Any, pkt: Any) -> None:
                try:
                    pressed = bool(getattr(pkt, "pressed", False))
                    LOGGER.info("Botón físico del lomo de Cozmo: pressed=%s", pressed)
                    if self._on_button is not None:
                        self._on_button(pressed)
                except Exception as exc:
                    LOGGER.exception("Error procesando paquete ButtonPressed: %s", exc)

            cli.add_handler(button_cls, _handle_button)

        for evt_name in ("EvtConnectionLost", "EvtRobotDisconnected"):
            evt_cls = getattr(pycozmo.event, evt_name, None)
            if evt_cls is not None:
                def _handle_disconnect(_client: Any, *_args: Any, _name: str = evt_name) -> None:
                    if self._on_disconnect is not None:
                        self._on_disconnect(_name)

                cli.add_handler(evt_cls, _handle_disconnect)

        if on_camera_frame is not None:
            def _handle_camera(_client: Any, image: Any) -> None:
                try:
                    on_camera_frame(image)
                except Exception as exc:
                    LOGGER.exception("Error procesando frame de cámara: %s", exc)

            cli.add_handler(pycozmo.event.EvtNewRawCameraImage, _handle_camera)

        self._cli = cli

    def _require_client(self) -> Any:
        if self._cli is None:
            raise RobotConnectionError("No existe una conexión activa con Cozmo.")
        return self._cli

    def disconnect(self) -> None:
        self._drive_cancel.set()
        self._audio_cancel.set()
        cli = self._cli
        if cli is None:
            return
        self._cli = None
        try:
            with self._send_lock:
                cli.stop_all_motors()
        except Exception:
            pass
        try:
            # cli.disconnect() fija conn.state = IDLE (bloqueando Pings OOB) y encola Disconnect.
            # NO fijar st.disconnected=True antes, o SendThread saldría sin enviar Disconnect.
            cli.disconnect()
            # Permite a SendThread vaciar el paquete Disconnect por UDP antes de cerrar el socket.
            time.sleep(0.15)
            cli.stop()
        except Exception:
            pass

    def drive_wheels(
        self, lwheel_speed: float, rwheel_speed: float, duration: float | None = None
    ) -> None:
        cli = self._require_client()
        self._drive_cancel.clear()
        with self._send_lock:
            cli.drive_wheels(
                lwheel_speed=float(lwheel_speed),
                rwheel_speed=float(rwheel_speed),
                duration=None,
            )
        if duration is not None and duration > 0:
            cancelled = self._drive_cancel.wait(timeout=float(duration))
            if not cancelled and self._cli is not None:
                with self._send_lock:
                    cli.drive_wheels(lwheel_speed=0.0, rwheel_speed=0.0, duration=None)

    def stop_all_motors(self) -> None:
        self._drive_cancel.set()
        cli = self._cli
        if cli is None:
            return
        with self._send_lock:
            cli.stop_all_motors()

    def set_head_angle(self, angle_rad: float) -> None:
        cli = self._require_client()
        with self._send_lock:
            cli.set_head_angle(angle=float(angle_rad))

    def set_lift_height(self, height_mm: float) -> None:
        cli = self._require_client()
        with self._send_lock:
            cli.set_lift_height(height=float(height_mm))

    def set_head_light(self, enable: bool) -> None:
        cli = self._require_client()
        with self._send_lock:
            cli.set_head_light(enable=bool(enable))

    def enable_camera(self, enable: bool, color: bool = False) -> None:
        cli = self._require_client()
        with self._send_lock:
            cli.enable_camera(enable=bool(enable), color=bool(color))

    def _encode_rle_cached(self, frame_128x32: np.ndarray) -> bytes:
        """Codifica un frame OLED 128x32 a RLE usando caché LRU para respuesta instantánea."""
        pycozmo = self._pycozmo
        if pycozmo is None:
            raise RobotConnectionError("No existe una conexión activa con Cozmo.")
        key = frame_128x32.tobytes()
        with self._rle_lock:
            cached = self._rle_cache.get(key)
            if cached is not None:
                self._rle_cache.move_to_end(key)
                return cached
        pil_img = frame_to_pil_image(frame_128x32)
        buf = bytes(pycozmo.image_encoder.ImageEncoder(pil_img).encode())
        with self._rle_lock:
            self._rle_cache[key] = buf
            self._rle_cache.move_to_end(key)
            while len(self._rle_cache) > self._rle_cache_max:
                self._rle_cache.popitem(last=False)
        return buf

    def precache_frame(self, frame_128x32: np.ndarray) -> None:
        """Precarga el buffer RLE de un frame OLED en segundo plano sin enviar paquetes."""
        if self._pycozmo is None:
            return
        self._encode_rle_cached(frame_128x32)

    def display_frame(self, frame_128x32: np.ndarray) -> None:
        cli = self._require_client()
        pycozmo = self._pycozmo
        buf = self._encode_rle_cached(frame_128x32)
        self._last_rle_buf = buf
        silence_pkt = pycozmo.protocol_encoder.OutputSilence()
        img_pkt = pycozmo.protocol_encoder.DisplayImage(image=buf)
        with self._send_lock:
            cli.conn.send(silence_pkt)
            cli.conn.send(img_pkt)

    def set_volume(self, level_u16: int) -> None:
        cli = self._require_client()
        clamped = max(0, min(65535, int(level_u16)))
        with self._send_lock:
            cli.set_volume(clamped)

    @staticmethod
    def _window_in_flight(cli: Any) -> int:
        """Retorna cuántos paquetes confiables siguen sin ACK en SendWindow."""
        conn = getattr(cli, "conn", None)
        st = getattr(conn, "send_thread", None)
        window = getattr(st, "window", None)
        lock = getattr(st, "lock", None)
        if window is None:
            return 0
        if lock is not None:
            with lock:
                return int((window.next_seq - window.expected_seq) % window.max_seq)
        return int((window.next_seq - window.expected_seq) % window.max_seq)

    def play_audio_frames(self, frames: list[bytes]) -> None:
        """Envía OutputAudio bajo demanda a 30 FPS con backpressure sobre SendWindow.

        - Nunca duplica DisplayImage en cada frame (reduce paquetes y bytes a la mitad).
        - Nunca lanza ráfagas sin control de flujo (evita saturar el ESP8266 / COZMO 01).
        """
        if not frames:
            return
        cli = self._require_client()
        pycozmo = self._pycozmo
        max_in_flight = 6
        congested_timeout_s = 0.45

        # Interrumpe cualquier audio previo y serializa la nueva reproducción.
        self._audio_cancel.set()
        with self._audio_lock:
            self._audio_cancel.clear()
            next_tick = time.perf_counter()
            aborted_congested = False
            for chunk in frames:
                if self._audio_cancel.is_set() or self._cli is None:
                    break

                # Control de flujo real: espera si SendWindow tiene >= 6 paquetes sin ACK.
                if self._window_in_flight(cli) >= max_in_flight:
                    wait_deadline = time.perf_counter() + congested_timeout_s
                    while self._window_in_flight(cli) >= max_in_flight:
                        if self._audio_cancel.is_set() or self._cli is None:
                            break
                        if time.perf_counter() >= wait_deadline:
                            aborted_congested = True
                            break
                        self._audio_cancel.wait(timeout=0.02)
                    next_tick = time.perf_counter()

                if aborted_congested or self._audio_cancel.is_set() or self._cli is None:
                    if aborted_congested:
                        LOGGER.warning(
                            "Audio abortado por backpressure (SendWindow congestionada >= %d paquetes); "
                            "protegiendo enlace Wi-Fi de Cozmo.",
                            max_in_flight,
                        )
                    break

                audio_pkt = pycozmo.protocol_encoder.OutputAudio(samples=chunk)
                with self._send_lock:
                    cli.conn.send(audio_pkt)

                next_tick += COZMO_AUDIO_FRAME_PERIOD_S
                sleep_s = next_tick - time.perf_counter()
                if sleep_s > 0:
                    if self._audio_cancel.wait(timeout=sleep_s):
                        break

            if self._cli is not None and not aborted_congested:
                with self._send_lock:
                    cli.conn.send(pycozmo.protocol_encoder.OutputSilence())

    def play_audio(self, wav_path: str) -> None:
        frames = load_wav_to_cozmo_frames(wav_path)
        self.play_audio_frames(frames)

    def set_backpack_light(self, spec: BackpackLightSpec) -> None:
        cli = self._require_client()
        pycozmo = self._pycozmo
        on_color = pycozmo.lights.Color(rgb=spec.on_rgb).to_int16()
        off_color = pycozmo.lights.Color(rgb=spec.effective_off_rgb).to_int16()
        state = pycozmo.protocol_encoder.LightState(
            on_color=on_color,
            off_color=off_color,
            on_frames=spec.on_frames,
            off_frames=spec.off_frames,
            transition_on_frames=spec.transition_on_frames,
            transition_off_frames=spec.transition_off_frames,
        )
        with self._send_lock:
            cli.set_all_backpack_lights(state)


@dataclass(frozen=True)
class CameraFramePacket:
    """Frame JPEG comprimido de la cámara de Cozmo (320x240) con metadatos de brillo."""

    frame_seq: int
    jpeg_bytes: bytes
    width: int
    height: int
    brightness: float
    ir_light_on: bool
    timestamp_ms: int
    gray_small: np.ndarray | None = None


def encode_camera_image(
    image: Any, *, jpeg_quality: int = 72
) -> tuple[bytes, int, int, float, np.ndarray | None]:
    """Convierte una imagen de cámara (PIL.Image o payload de pruebas) a JPEG liviano."""
    if isinstance(image, dict) and "jpeg_bytes" in image:
        raw_gray = image.get("gray_small")
        gray_small = np.asarray(raw_gray, dtype=np.uint8) if raw_gray is not None else None
        return (
            bytes(image["jpeg_bytes"]),
            int(image.get("width", 320)),
            int(image.get("height", 240)),
            float(image.get("brightness", 128.0)),
            gray_small,
        )

    gray = image.convert("L") if hasattr(image, "convert") else image
    width, height = getattr(gray, "size", (320, 240))
    arr = np.asarray(gray, dtype=np.uint8)
    brightness = float(arr.mean()) if arr.size > 0 else 0.0
    gray_small = arr[::4, ::4].copy() if arr.ndim == 2 and arr.size > 0 else None

    quality = max(20, min(95, int(jpeg_quality)))
    buf = io.BytesIO()
    gray.save(buf, format="JPEG", quality=quality, optimize=False)
    return buf.getvalue(), int(width), int(height), round(brightness, 1), gray_small


@dataclass(frozen=True)
class DriveOutcome:
    """Resultado trazable de una solicitud de movimiento seguro."""

    executed: bool
    validation: DriveValidation
    message: str | None = None


class BitxoRobotClient:
    """Controlador principal de Bitxo con seguridad anticaídas obligatoria en cada acción."""

    HEAD_MIN_DEG = -25.0
    HEAD_MAX_DEG = 44.5
    LIFT_MIN_MM = 32.0
    LIFT_MAX_MM = 92.0

    def __init__(
        self,
        *,
        transport: RobotTransport,
        guardian: CliffSafetyGuardian,
        oled: OledExpressionEngine,
        settings: SettingsRepository,
        logs: InteractionLogRepository,
        translator: Translator,
    ) -> None:
        self.transport = transport
        self.guardian = guardian
        self.oled = oled
        self.settings = settings
        self.logs = logs
        self.translator = translator

        self._lock = threading.RLock()
        self._connected = False
        self._latest_telemetry: RobotTelemetry | None = None
        self._latest_camera_frame: CameraFramePacket | None = None
        self._telemetry_event = threading.Event()
        self._cliff_samples_buffer: list[float] | None = None
        self._retreat_in_progress = False
        self._reflex_idle_event = threading.Event()
        self._reflex_idle_event.set()
        self._on_reflex_callback: Callable[[ReflexDirective], None] | None = None
        self._on_telemetry_callback: Callable[[RobotTelemetry], None] | None = None
        self._on_camera_callback: Callable[[CameraFramePacket], None] | None = None
        self._on_disconnect_callback: Callable[[str], None] | None = None
        self._on_button_callback: Callable[[bool], None] | None = None
        self._camera_seq = 0
        self._last_camera_emit_mono = 0.0
        self._ir_light_mode = "auto" if bool(settings.get("camera.auto_ir_light")) else "off"
        self._ir_light_on = False
        self._pending_camera_image: Any = None
        self._camera_wakeup = threading.Event()
        self._stop_workers = threading.Event()
        self._camera_thread: threading.Thread | None = None
        self._watchdog_thread: threading.Thread | None = None
        self._last_telemetry_mono: float = 0.0
        # Mayor que el timeout ARQ nativo de PyCozmo (5.0 s) para permitir recuperación Wi-Fi.
        self._watchdog_timeout_s: float = 7.0
        # Cozmo conserva el OLED ~30 s; refrescar 1 par cada 12 s mantiene ojos vivos sin ruido.
        self._oled_refresh_interval_s: float = 12.0
        self._last_oled_frame: np.ndarray | None = None
        self._last_oled_sent_mono: float = 0.0
        self._camera_enabled: bool = False
        self._continuous_drive_deadline: float = 0.0
        self._continuous_drive_speeds: tuple[float, float] = (0.0, 0.0)
        self._last_actuator_move_mono: float = 0.0
        self.audio_engine = CozmoAudioEngine()
        self._audio_mode: str = str(settings.get("audio.mode"))
        self._audio_volume: int = max(0, min(100, int(settings.get("audio.volume"))))
        self._backpack_preset: str = str(settings.get("lights.backpack_preset"))
        self._backpack_spec: BackpackLightSpec = (
            BACKPACK_LIGHT_PRESETS.get(self._backpack_preset)
            or BACKPACK_LIGHT_PRESETS["idle_blue"]
        )

        if hasattr(self.transport, "set_disconnect_handler"):
            self.transport.set_disconnect_handler(self._handle_unexpected_disconnect)
        if hasattr(self.transport, "set_button_handler"):
            self.transport.set_button_handler(self._handle_button_event)

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def latest_telemetry(self) -> RobotTelemetry | None:
        with self._lock:
            return self._latest_telemetry

    @property
    def latest_camera_frame(self) -> CameraFramePacket | None:
        with self._lock:
            return self._latest_camera_frame

    @property
    def ir_light_mode(self) -> str:
        return self._ir_light_mode

    @property
    def ir_light_on(self) -> bool:
        return self._ir_light_on

    @property
    def camera_enabled(self) -> bool:
        return self._camera_enabled

    @property
    def audio_mode(self) -> str:
        return self._audio_mode

    @property
    def audio_volume(self) -> int:
        return self._audio_volume

    @property
    def backpack_light(self) -> BackpackLightSpec:
        return self._backpack_spec

    @property
    def last_actuator_move_mono(self) -> float:
        return self._last_actuator_move_mono

    def set_reflex_callback(self, callback: Callable[[ReflexDirective], None] | None) -> None:
        self._on_reflex_callback = callback

    def set_telemetry_callback(self, callback: Callable[[RobotTelemetry], None] | None) -> None:
        self._on_telemetry_callback = callback

    def set_camera_callback(self, callback: Callable[[CameraFramePacket], None] | None) -> None:
        self._on_camera_callback = callback

    def set_disconnect_callback(self, callback: Callable[[str], None] | None) -> None:
        self._on_disconnect_callback = callback

    def set_button_callback(self, callback: Callable[[bool], None] | None) -> None:
        self._on_button_callback = callback

    def _handle_button_event(self, pressed: bool) -> None:
        if self._on_button_callback is not None:
            self._on_button_callback(pressed)

    def connect(
        self,
        on_camera_frame: Callable[[Any], None] | None = None,
        *,
        enable_camera: bool = False,
        reset_odometry_map: bool = True,
        enable_watchdog: bool = False,
    ) -> None:
        def _camera_bridge(raw_image: Any) -> None:
            self._enqueue_raw_camera_image(raw_image)
            if on_camera_frame is not None:
                on_camera_frame(raw_image)

        self._stop_workers.clear()
        self._pending_camera_image = None
        self._camera_wakeup.clear()
        self._last_telemetry_mono = time.monotonic()

        self.transport.connect(
            on_telemetry=self._on_telemetry,
            on_camera_frame=_camera_bridge,
        )
        self._connected = True
        if reset_odometry_map:
            self.guardian.reset_session_map()

        self._camera_thread = threading.Thread(
            target=self._camera_worker_loop,
            name="bitxo-camera-encoder",
            daemon=True,
        )
        self._camera_thread.start()

        if enable_watchdog:
            self._watchdog_thread = threading.Thread(
                target=self._watchdog_loop,
                name="bitxo-link-watchdog",
                daemon=True,
            )
            self._watchdog_thread.start()

        self.show_expression("neutral", transition_steps=1)
        self._apply_initial_audio_and_lights()
        self._start_oled_warmup()
        if enable_camera:
            self.enable_camera_stream(True)

    def _apply_initial_audio_and_lights(self) -> None:
        try:
            self._apply_volume_hw(self._audio_volume)
        except Exception as exc:
            LOGGER.debug("No se pudo aplicar volumen inicial: %s", exc)
        try:
            self._apply_backpack_hw(self._backpack_spec)
        except Exception as exc:
            LOGGER.debug("No se pudo aplicar luz RGB inicial del lomo: %s", exc)

    def _apply_volume_hw(self, percent: int) -> None:
        if hasattr(self.transport, "set_volume"):
            level_u16 = int(round((max(0, min(100, percent)) / 100.0) * 65535))
            self.transport.set_volume(level_u16)

    def _apply_backpack_hw(self, spec: BackpackLightSpec) -> None:
        if hasattr(self.transport, "set_backpack_light"):
            self.transport.set_backpack_light(spec)

    def set_audio_volume(self, percent: int) -> int:
        clamped = max(0, min(100, int(percent)))
        self._audio_volume = clamped
        self.settings.set("audio.volume", clamped)
        if self._connected:
            self._apply_volume_hw(clamped)
        return clamped

    def set_audio_mode(self, mode: str) -> str:
        normalized = mode.strip().lower()
        if normalized not in ("silent", "sfx", "tts", "all"):
            raise ValueError(f"Modo de audio inválido: '{mode}'. Usa silent, sfx, tts o all.")
        self._audio_mode = normalized
        self.settings.set("audio.mode", normalized)
        return normalized

    def play_sfx(self, effect_code: str, *, force: bool = False) -> bool:
        """Reproduce un SFX robótico en el parlante de Cozmo respetando audio.mode."""
        if not self._connected:
            raise RobotConnectionError(self.translator.t("web.robot.not_connected_error"))
        if not force and self._audio_mode not in ("sfx", "all"):
            return False
        if not hasattr(self.transport, "play_audio_frames"):
            raise AudioUnavailableError("El transporte activo no soporta salida de audio.")
        frames = self.audio_engine.get_sfx_frames(effect_code)
        self.transport.play_audio_frames(frames)
        return True

    def speak_tts(self, text: str) -> bool:
        """Sintetiza y reproduce voz en español con Piper TTS en Cozmo (sin fallback silencioso)."""
        if not self._connected:
            raise RobotConnectionError(self.translator.t("web.robot.not_connected_error"))
        if self._audio_mode not in ("tts", "all"):
            return False
        voice = self.settings.get_str("audio.tts_voice")
        frames = self.audio_engine.synthesize_tts_frames(text, voice=voice)
        self._apply_volume_hw(self._audio_volume)
        self.transport.play_audio_frames(frames)
        return True

    def set_backpack_preset(self, preset_code: str) -> BackpackLightSpec:
        spec = get_backpack_preset(preset_code)
        self._backpack_preset = spec.code
        self._backpack_spec = spec
        self.settings.set("lights.backpack_preset", spec.code)
        if self._connected:
            self._apply_backpack_hw(spec)
        return spec

    def set_backpack_rgb(self, r: int, g: int, b: int, *, pulse: bool = False) -> BackpackLightSpec:
        spec = build_custom_light_spec(r, g, b, pulse=pulse)
        self._backpack_preset = spec.code
        self._backpack_spec = spec
        if self._connected:
            self._apply_backpack_hw(spec)
        return spec

    def _start_oled_warmup(self) -> None:
        """Precalcula frames y buffers RLE en segundo plano para que el primer clic sea inmediato."""
        def _warmup() -> None:
            try:
                frames = self.oled.precompute_all()
                precache_fn = getattr(self.transport, "precache_frame", None)
                if callable(precache_fn):
                    for frame in frames.values():
                        if self._stop_workers.is_set() or not self._connected:
                            return
                        precache_fn(frame)
            except Exception as exc:
                LOGGER.debug("Warmup OLED omitido: %s", exc)

        threading.Thread(
            target=_warmup,
            name="bitxo-oled-warmup",
            daemon=True,
        ).start()

    def disconnect(self) -> None:
        self._stop_workers.set()
        self._camera_wakeup.set()
        self._camera_enabled = False
        if not self._connected:
            return
        try:
            self.transport.stop_all_motors()
        finally:
            self.transport.disconnect()
            with self._lock:
                self._connected = False
                self._ir_light_on = False
                self._latest_telemetry = None

    def _handle_unexpected_disconnect(self, reason: str) -> None:
        with self._lock:
            if not self._connected:
                return
            self._connected = False
            self._ir_light_on = False
            self._camera_enabled = False
            self._stop_workers.set()
            self._camera_wakeup.set()
            last_v = self._latest_telemetry.battery_voltage if self._latest_telemetry else None
            self._latest_telemetry = None

        try:
            self.transport.disconnect()
        except Exception:
            pass

        msg = self.translator.t(
            "robot.connection.lost",
            seconds=round(self._watchdog_timeout_s, 1),
        )
        LOGGER.warning("%s (%s, last_battery_v=%s)", msg, reason, last_v)
        self.logs.record(
            event_type="connection_lost",
            source="watchdog",
            summary=msg,
            payload={"reason": reason, "last_battery_v": last_v},
        )
        if self._on_disconnect_callback is not None:
            self._on_disconnect_callback(msg)

    def _watchdog_loop(self) -> None:
        while not self._stop_workers.wait(timeout=0.25):
            if not self._connected:
                return
            now = time.monotonic()

            # Dead-man switch para control continuo (si el cliente suelta red/botón sin enviar STOP).
            if self._continuous_drive_deadline > 0.0 and now >= self._continuous_drive_deadline:
                with self._lock:
                    self._continuous_drive_deadline = 0.0
                    self._continuous_drive_speeds = (0.0, 0.0)
                try:
                    self.transport.stop_all_motors()
                except Exception:
                    pass

            elapsed = now - self._last_telemetry_mono
            if elapsed >= self._watchdog_timeout_s:
                self._handle_unexpected_disconnect(f"telemetry_timeout_{elapsed:.1f}s")
                return
            # Cozmo borra el OLED tras ~30 s sin recibir DisplayImage; refrescar 1 frame cada 12 s.
            if (
                self._last_oled_frame is not None
                and (now - self._last_oled_sent_mono) >= self._oled_refresh_interval_s
            ):
                try:
                    self.transport.display_frame(self._last_oled_frame)
                    self._last_oled_sent_mono = now
                except Exception as exc:
                    LOGGER.debug("Error refrescando OLED periódico: %s", exc)

    def enable_camera_stream(self, enable: bool) -> None:
        if not self._connected:
            raise RobotConnectionError(self.translator.t("web.robot.not_connected_error"))
        self.transport.enable_camera(enable=bool(enable), color=False)
        self._camera_enabled = bool(enable)

    def stop(self) -> None:
        if not self._connected:
            raise RobotConnectionError(self.translator.t("web.robot.not_connected_error"))
        with self._lock:
            self._continuous_drive_deadline = 0.0
            self._continuous_drive_speeds = (0.0, 0.0)
        self.transport.stop_all_motors()

    def start_continuous_drive(
        self,
        lwheel_speed_mmps: float,
        rwheel_speed_mmps: float,
        *,
        lease_s: float = 1.5,
    ) -> DriveOutcome:
        """Inicia o renueva movimiento continuo seguro en 1 solo paquete UDP (hasta stop o timeout)."""
        if not self._connected:
            raise RobotConnectionError(self.translator.t("web.robot.not_connected_error"))
        telemetry = self.latest_telemetry
        pose = telemetry.pose if telemetry is not None else None
        validation = self.guardian.validate_drive_command(
            lwheel_speed_mmps=lwheel_speed_mmps,
            rwheel_speed_mmps=rwheel_speed_mmps,
            duration_s=0.35,
            pose=pose,
        )
        message = (
            self.translator.t(validation.reason_key, **(validation.reason_params or {}))
            if validation.reason_key
            else None
        )
        if validation.verdict == SafetyVerdict.BLOCKED:
            with self._lock:
                self._continuous_drive_deadline = 0.0
                self._continuous_drive_speeds = (0.0, 0.0)
            if telemetry is None or abs(telemetry.lwheel_speed_mmps) > 1.0 or abs(telemetry.rwheel_speed_mmps) > 1.0:
                self.transport.stop_all_motors()
            if message:
                LOGGER.warning(message)
            return DriveOutcome(executed=False, validation=validation, message=message)

        new_speeds = (validation.lwheel_speed_mmps, validation.rwheel_speed_mmps)
        with self._lock:
            already_same = (
                self._continuous_drive_deadline > time.monotonic()
                and self._continuous_drive_speeds == new_speeds
            )
            self._continuous_drive_deadline = time.monotonic() + max(0.3, float(lease_s))
            self._continuous_drive_speeds = new_speeds

        # Si ya está rodando a la misma velocidad, renovar lease sin reenviar paquetes redundantes.
        self._last_actuator_move_mono = time.monotonic()
        if not already_same:
            self.transport.drive_wheels(
                lwheel_speed=new_speeds[0],
                rwheel_speed=new_speeds[1],
                duration=None,
            )
        return DriveOutcome(executed=True, validation=validation, message=message)

    def set_head_angle_deg(self, angle_deg: float) -> float:
        if not self._connected:
            raise RobotConnectionError(self.translator.t("web.robot.not_connected_error"))
        clamped = max(self.HEAD_MIN_DEG, min(self.HEAD_MAX_DEG, float(angle_deg)))
        self._last_actuator_move_mono = time.monotonic()
        self.transport.set_head_angle(math.radians(clamped))
        return clamped

    def set_lift_height_mm(self, height_mm: float) -> float:
        if not self._connected:
            raise RobotConnectionError(self.translator.t("web.robot.not_connected_error"))
        clamped = max(self.LIFT_MIN_MM, min(self.LIFT_MAX_MM, float(height_mm)))
        self._last_actuator_move_mono = time.monotonic()
        self.transport.set_lift_height(clamped)
        return clamped

    def set_ir_light_mode(self, mode: str) -> str:
        normalized = mode.strip().lower()
        if normalized not in ("auto", "on", "off"):
            raise ValueError(f"Modo de luz IR inválido: '{mode}'. Usa auto, on u off.")
        self._ir_light_mode = normalized
        self.settings.set("camera.auto_ir_light", normalized == "auto")
        if self._connected:
            if normalized == "on":
                self._apply_ir_light(True)
            elif normalized == "off":
                self._apply_ir_light(False)
        return normalized

    def _apply_ir_light(self, enable: bool) -> None:
        if enable == self._ir_light_on:
            return
        self.transport.set_head_light(enable)
        self._ir_light_on = enable

    def _enqueue_raw_camera_image(self, raw_image: Any) -> None:
        """Almacena el último frame sin hacer trabajo pesado en el hilo receptor de PyCozmo."""
        with self._lock:
            self._pending_camera_image = raw_image
        self._camera_wakeup.set()

    def _camera_worker_loop(self) -> None:
        """Hilo separado de codificación JPEG para no bloquear los pings UDP de PyCozmo."""
        while not self._stop_workers.is_set():
            self._camera_wakeup.wait(timeout=0.5)
            self._camera_wakeup.clear()
            if self._stop_workers.is_set() or not self._connected:
                return
            with self._lock:
                raw_image = self._pending_camera_image
                self._pending_camera_image = None
            if raw_image is None:
                continue
            try:
                self._process_camera_image(raw_image)
            except Exception as exc:
                LOGGER.warning("Error codificando frame de cámara: %s", exc)

    def _process_camera_image(self, raw_image: Any) -> None:
        max_fps = max(1.0, float(self.settings.get("camera.stream_max_fps")))
        now = time.monotonic()
        if (now - self._last_camera_emit_mono) < (1.0 / max_fps):
            return
        self._last_camera_emit_mono = now

        quality = int(self.settings.get("camera.jpeg_quality"))
        jpeg_bytes, width, height, brightness, gray_small = encode_camera_image(
            raw_image, jpeg_quality=quality
        )

        # Control automático con histéresis para evitar parpadeo del LED IR en luz límite.
        if self._connected and self._ir_light_mode == "auto":
            threshold = float(self.settings.get("camera.auto_ir_light_threshold"))
            if not self._ir_light_on and brightness < threshold:
                self._apply_ir_light(True)
            elif self._ir_light_on and brightness > (threshold + 18.0):
                self._apply_ir_light(False)

        with self._lock:
            self._camera_seq += 1
            packet = CameraFramePacket(
                frame_seq=self._camera_seq,
                jpeg_bytes=jpeg_bytes,
                width=width,
                height=height,
                brightness=brightness,
                ir_light_on=self._ir_light_on,
                timestamp_ms=int(time.time() * 1000),
                gray_small=gray_small,
            )
            self._latest_camera_frame = packet

        if self._on_camera_callback is not None:
            self._on_camera_callback(packet)

    def wait_for_telemetry(self, timeout_s: float = 5.0) -> RobotTelemetry:
        """Espera el primer paquete de telemetría real del robot."""
        if not self._telemetry_event.wait(timeout=timeout_s):
            raise TimeoutError(
                f"No se recibió telemetría RobotState de Cozmo en {timeout_s:.1f} s."
            )
        telemetry = self.latest_telemetry
        assert telemetry is not None
        return telemetry

    def _on_telemetry(self, telemetry: RobotTelemetry) -> None:
        with self._lock:
            self._latest_telemetry = telemetry
            self._last_telemetry_mono = time.monotonic()
            self._telemetry_event.set()
            if self._cliff_samples_buffer is not None:
                self._cliff_samples_buffer.append(telemetry.cliff_raw)

        was_picked_up = self.guardian.is_picked_up
        was_emergency = self.guardian.emergency_latched
        directive = self.guardian.process_telemetry(telemetry)
        recovered_from_alert = (
            (was_emergency and not self.guardian.emergency_latched)
            or (was_picked_up and not self.guardian.is_picked_up)
        )
        if recovered_from_alert and directive.action == ReflexActionType.NONE:
            threading.Thread(
                target=self.restore_visual_state,
                name="bitxo-restore-visual",
                daemon=True,
            ).start()
        if directive.action == ReflexActionType.STOP_AND_RETREAT:
            with self._lock:
                self._continuous_drive_deadline = 0.0
                self._continuous_drive_speeds = (0.0, 0.0)
            # Parada de emergencia inmediata (no bloqueante) en el hilo receptor;
            # el retroceso con espera y logging corre en hilo aparte para no trabar PyCozmo.
            self.transport.stop_all_motors()
            self._schedule_cliff_reflex(directive)
        elif directive.action == ReflexActionType.STOP_PICKED_UP:
            with self._lock:
                self._continuous_drive_deadline = 0.0
                self._continuous_drive_speeds = (0.0, 0.0)
            self._execute_picked_up_stop(directive)
        elif self._continuous_drive_deadline > time.monotonic():
            # Supervisión en vivo de geocerca durante conducción continua.
            l_spd, r_spd = self._continuous_drive_speeds
            live_check = self.guardian.validate_drive_command(
                lwheel_speed_mmps=l_spd,
                rwheel_speed_mmps=r_spd,
                duration_s=0.25,
                pose=telemetry.pose,
            )
            if live_check.verdict == SafetyVerdict.BLOCKED:
                with self._lock:
                    self._continuous_drive_deadline = 0.0
                    self._continuous_drive_speeds = (0.0, 0.0)
                self.transport.stop_all_motors()

        if directive.action != ReflexActionType.NONE and self._on_reflex_callback is not None:
            self._on_reflex_callback(directive)

        if self._on_telemetry_callback is not None:
            self._on_telemetry_callback(telemetry)

    def _schedule_cliff_reflex(self, directive: ReflexDirective) -> None:
        with self._lock:
            if self._retreat_in_progress:
                return
            self._retreat_in_progress = True
            self._reflex_idle_event.clear()

        # En pruebas sincronizadas o producción siempre ejecutamos el retroceso fuera del hilo receptor,
        # salvo si duration <= 0; un hilo daemon dedicado evita bloquear la recepción UDP de PyCozmo.
        worker = threading.Thread(
            target=self._run_cliff_reflex_worker,
            args=(directive,),
            name="bitxo-cliff-reflex",
            daemon=True,
        )
        worker.start()

    def _run_cliff_reflex_worker(self, directive: ReflexDirective) -> None:
        try:
            self.show_expression("cliff_panic", transition_steps=1)
            try:
                self._apply_backpack_hw(BACKPACK_LIGHT_PRESETS["alert_red"])
            except Exception:
                pass
            if self._audio_mode in ("sfx", "all"):
                threading.Thread(
                    target=self._safe_play_reflex_sfx,
                    args=("alert_soft",),
                    name="bitxo-reflex-sfx",
                    daemon=True,
                ).start()

            validation = self.guardian.validate_drive_command(
                lwheel_speed_mmps=-directive.retreat_speed_mmps,
                rwheel_speed_mmps=-directive.retreat_speed_mmps,
                duration_s=directive.retreat_duration_s,
                allow_emergency_retreat=True,
            )
            if validation.verdict != SafetyVerdict.BLOCKED and directive.retreat_duration_s > 0:
                self.transport.drive_wheels(
                    lwheel_speed=validation.lwheel_speed_mmps,
                    rwheel_speed=validation.rwheel_speed_mmps,
                    duration=directive.retreat_duration_s,
                )

            msg = self.translator.t(
                directive.reason_key or "safety.cliff.detected",
                **(directive.reason_params or {}),
            )
            self.logs.record(
                event_type="cliff_reflex",
                source="safety_guardian",
                summary=msg,
                payload={
                    "cliff_pose": (
                        {
                            "x_mm": round(directive.cliff_pose.x_mm, 1),
                            "y_mm": round(directive.cliff_pose.y_mm, 1),
                        }
                        if directive.cliff_pose
                        else None
                    )
                },
            )
            LOGGER.warning(msg)
        finally:
            with self._lock:
                self._retreat_in_progress = False
                self._reflex_idle_event.set()

    def restore_visual_state(self) -> None:
        """Restaura luz RGB activa y cara normal tras salir de alerta roja o levantamiento."""
        if not self._connected:
            return
        try:
            self._apply_backpack_hw(self._backpack_spec)
        except Exception as exc:
            LOGGER.debug("No se pudo restaurar luz RGB tras recuperación: %s", exc)
        if self.oled.current_expression in ("cliff_panic", "suspicious"):
            try:
                self.show_expression("neutral", transition_steps=1)
            except Exception as exc:
                LOGGER.debug("No se pudo restaurar cara OLED tras recuperación: %s", exc)

    def _safe_play_reflex_sfx(self, effect_code: str) -> None:
        try:
            if self._connected:
                self.play_sfx(effect_code)
        except Exception as exc:
            LOGGER.debug("Error reproduciendo SFX de reflejo: %s", exc)

    def wait_for_reflex_idle(self, timeout_s: float = 2.0) -> bool:
        """Espera a que finalice cualquier retroceso reflejo en segundo plano."""
        return self._reflex_idle_event.wait(timeout=timeout_s)

    def _execute_picked_up_stop(self, directive: ReflexDirective) -> None:
        # Freno instantáneo en el hilo receptor; el cambio de cara OLED corre en hilo aparte.
        self.transport.stop_all_motors()
        msg = self.translator.t(directive.reason_key or "safety.picked_up")
        LOGGER.info(msg)
        threading.Thread(
            target=self._show_picked_up_face_async,
            name="bitxo-picked-up-oled",
            daemon=True,
        ).start()

    def _show_picked_up_face_async(self) -> None:
        try:
            if self._connected:
                self.show_expression("suspicious", transition_steps=1)
        except Exception as exc:
            LOGGER.debug("Error mostrando expresión picked_up: %s", exc)

    def calibrate_current_surface(
        self,
        profile_name: str,
        *,
        sample_count: int = 30,
        timeout_s: float = 5.0,
    ) -> CalibrationOutcome:
        """Recolecta muestras reales del sensor IR con el robot detenido y calibra la mesa."""
        self.transport.stop_all_motors()
        buffer: list[float] = []
        with self._lock:
            self._cliff_samples_buffer = buffer

        deadline = time.monotonic() + timeout_s
        try:
            while time.monotonic() < deadline:
                with self._lock:
                    if len(buffer) >= sample_count:
                        break
                time.sleep(0.02)
            with self._lock:
                collected = list(buffer)
        finally:
            with self._lock:
                self._cliff_samples_buffer = None

        if len(collected) < CliffSafetyGuardian.MIN_CALIBRATION_SAMPLES:
            raise TimeoutError(
                f"Muestras IR insuficientes ({len(collected)}/{sample_count}) en {timeout_s:.1f} s."
            )

        outcome = self.guardian.calibrate_surface(profile_name, collected)
        msg = self.translator.t(outcome.reason_key, **outcome.reason_params)
        self.logs.record(
            event_type="surface_calibration",
            source="safety_guardian",
            summary=msg,
            payload={
                "profile": outcome.profile.name,
                "baseline_ir": outcome.profile.baseline_ir,
                "cliff_threshold": outcome.profile.cliff_threshold,
                "usable": outcome.usable,
            },
        )
        return outcome

    def safe_drive(
        self,
        lwheel_speed_mmps: float,
        rwheel_speed_mmps: float,
        duration_s: float = 0.5,
    ) -> DriveOutcome:
        """Envía movimiento a las orugas solo si pasa todas las capas de seguridad."""
        telemetry = self.latest_telemetry
        pose = telemetry.pose if telemetry is not None else None
        validation = self.guardian.validate_drive_command(
            lwheel_speed_mmps=lwheel_speed_mmps,
            rwheel_speed_mmps=rwheel_speed_mmps,
            duration_s=duration_s,
            pose=pose,
        )
        message = (
            self.translator.t(validation.reason_key, **(validation.reason_params or {}))
            if validation.reason_key
            else None
        )

        if validation.verdict == SafetyVerdict.BLOCKED:
            # Solo envía StopAllMotors si alguna oruga estaba en movimiento para no saturar UDP.
            if telemetry is None or abs(telemetry.lwheel_speed_mmps) > 1.0 or abs(telemetry.rwheel_speed_mmps) > 1.0:
                self.transport.stop_all_motors()
            if message:
                LOGGER.warning(message)
            return DriveOutcome(executed=False, validation=validation, message=message)

        self._last_actuator_move_mono = time.monotonic()
        self.transport.drive_wheels(
            lwheel_speed=validation.lwheel_speed_mmps,
            rwheel_speed=validation.rwheel_speed_mmps,
            duration=duration_s,
        )
        self._last_actuator_move_mono = time.monotonic()
        return DriveOutcome(executed=True, validation=validation, message=message)

    def show_expression(self, name: str, *, transition_steps: int = 1) -> None:
        """Muestra una expresión OLED inmediata (1 paso) o interpolada al FPS configurado."""
        if transition_steps <= 1:
            frame = self.oled.render_expression(name)
            self.transport.display_frame(frame)
            self._last_oled_frame = frame
            self._last_oled_sent_mono = time.monotonic()
            return

        fps = max(1, self.settings.get_int("oled.fps"))
        delay = 1.0 / fps
        frames = self.oled.render_transition(name, steps=transition_steps)
        last_idx = len(frames) - 1
        for idx, frame in enumerate(frames):
            self.transport.display_frame(frame)
            self._last_oled_frame = frame
            self._last_oled_sent_mono = time.monotonic()
            if idx < last_idx:
                time.sleep(delay)

    def blink(self) -> None:
        """Ejecuta un parpadeo natural sobre la expresión OLED activa sin espera final muerta."""
        fps = max(1, self.settings.get_int("oled.fps"))
        delay = 1.0 / fps
        frames = self.oled.render_blink()
        last_idx = len(frames) - 1
        for idx, frame in enumerate(frames):
            self.transport.display_frame(frame)
            self._last_oled_frame = frame
            self._last_oled_sent_mono = time.monotonic()
            if idx < last_idx:
                time.sleep(delay)

    def assess_current_battery(self) -> BatteryAssessment:
        """Evalúa la salud de batería según la telemetría más reciente."""
        telemetry = self.latest_telemetry
        if telemetry is None:
            raise RuntimeError("Aún no se recibe telemetría para evaluar batería.")
        return assess_battery(
            telemetry.battery_voltage,
            low_volts=self.settings.get_float("battery.low_volts"),
            critical_volts=self.settings.get_float("battery.critical_volts"),
            charging_volts=self.settings.get_float("battery.charging_volts"),
            on_charger_flag=telemetry.is_on_charger,
        )
