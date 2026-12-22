"""Hub central WebSocket con backpressure, telemetría en vivo y despacho de comandos."""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from bitxo.db.repositories import (
    InteractionLogRepository,
    OledExpressionRepository,
    RobotStateRepository,
    SettingsRepository,
)
from bitxo.i18n import Translator, format_number, resolve_locale
from bitxo.robot import (
    BitxoRobotClient,
    CameraFramePacket,
    ReflexActionType,
    ReflexDirective,
    RobotConnectionError,
    RobotTelemetry,
)
from bitxo.web.protocol import (
    EDITABLE_SETTINGS_SPEC,
    build_envelope,
    validate_editable_setting,
)

LOGGER = logging.getLogger(__name__)


@dataclass
class SubscriberChannel:
    """Canal acotado por cliente WebSocket (evita colas ilimitadas en Raspberry Pi 3B)."""

    subscriber_id: str
    locale: str = "es-419"
    event_queue: asyncio.Queue[dict[str, Any]] = field(
        default_factory=lambda: asyncio.Queue(maxsize=32)
    )
    latest_camera_msg: dict[str, Any] | None = None
    camera_ready: asyncio.Event = field(default_factory=asyncio.Event)
    dropped_events: int = 0
    dropped_frames: int = 0

    def push_event(self, message: dict[str, Any]) -> None:
        if self.event_queue.full():
            try:
                self.event_queue.get_nowait()
                self.dropped_events += 1
            except asyncio.QueueEmpty:
                pass
        try:
            self.event_queue.put_nowait(message)
        except asyncio.QueueFull:
            self.dropped_events += 1

    def push_camera(self, message: dict[str, Any]) -> None:
        if self.latest_camera_msg is not None:
            self.dropped_frames += 1
        self.latest_camera_msg = message
        self.camera_ready.set()

    def pop_camera(self) -> dict[str, Any] | None:
        msg = self.latest_camera_msg
        self.latest_camera_msg = None
        self.camera_ready.clear()
        return msg


class BitxoWebHub:
    """Orquesta robot, telemetría, cámara y suscriptores WebSocket sin acoplarse a HTTP."""

    def __init__(
        self,
        *,
        robot: BitxoRobotClient,
        settings: SettingsRepository,
        oled_repo: OledExpressionRepository,
        robot_state_repo: RobotStateRepository,
        logs: InteractionLogRepository,
        translator: Translator,
    ) -> None:
        self.robot = robot
        self.settings = settings
        self.oled_repo = oled_repo
        self.robot_state_repo = robot_state_repo
        self.logs = logs
        self.translator = translator

        self._loop: asyncio.AbstractEventLoop | None = None
        self._subscribers: dict[str, SubscriberChannel] = {}
        self._seq: int = 0
        self._last_telemetry_emit_mono: float = 0.0
        self._last_map_revision: int = self.robot.guardian.spatial_map.revision
        self._camera_fps_window: list[float] = []
        self._drive_in_flight: bool = False
        self._oled_in_flight: bool = False
        self._pending_expression: str | None = None

        # Enlaza callbacks del cliente Cozmo hacia el hub.
        self.robot.set_telemetry_callback(self._on_robot_telemetry_threadsafe)
        self.robot.set_camera_callback(self._on_robot_camera_threadsafe)
        self.robot.set_reflex_callback(self._on_robot_reflex_threadsafe)
        self.robot.set_disconnect_callback(self._on_robot_disconnect_threadsafe)

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def register_subscriber(self, subscriber_id: str, locale: str | None = None) -> SubscriberChannel:
        channel = SubscriberChannel(
            subscriber_id=subscriber_id,
            locale=resolve_locale(locale or self.translator.locale),
        )
        self._subscribers[subscriber_id] = channel
        return channel

    def unregister_subscriber(self, subscriber_id: str) -> None:
        self._subscribers.pop(subscriber_id, None)

    def broadcast_event(self, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        envelope = build_envelope(event_type, self._next_seq(), payload)
        for sub in list(self._subscribers.values()):
            sub.push_event(envelope)
        return envelope

    def broadcast_camera(self, payload: dict[str, Any]) -> dict[str, Any]:
        envelope = build_envelope("camera_frame", self._next_seq(), payload)
        for sub in list(self._subscribers.values()):
            sub.push_camera(envelope)
        return envelope

    def _serialize_telemetry(self, telemetry: RobotTelemetry | None, locale: str) -> dict[str, Any] | None:
        if telemetry is None:
            return None
        battery = self.robot.assess_current_battery()
        return {
            "timestamp_ms": telemetry.timestamp_ms,
            "pose": {
                "x_mm": round(telemetry.pose.x_mm, 1),
                "y_mm": round(telemetry.pose.y_mm, 1),
                "angle_rad": round(telemetry.pose.angle_rad, 4),
                "angle_deg": round(telemetry.pose.angle_rad * 57.2957795, 1),
            },
            "battery": {
                "voltage": battery.voltage,
                "percent": battery.percent,
                "status": battery.status,
                "label": self.translator.t(
                    battery.i18n_key,
                    locale=locale,
                    voltage=format_number(battery.voltage, locale, decimals=2),
                    percent=battery.percent,
                ),
            },
            "cliff_raw": round(telemetry.cliff_raw, 1),
            "cliff_channels": [round(v, 1) for v in telemetry.cliff_channels],
            "head_angle_deg": round(telemetry.head_angle_deg, 1),
            "lift_height_mm": round(telemetry.lift_height_mm, 1),
            "lwheel_speed_mmps": round(telemetry.lwheel_speed_mmps, 1),
            "rwheel_speed_mmps": round(telemetry.rwheel_speed_mmps, 1),
            "is_on_charger": telemetry.is_on_charger,
            "is_charging": telemetry.is_charging,
            "is_picked_up": self.robot.guardian.is_picked_up,
            "emergency_latched": self.robot.guardian.emergency_latched,
        }

    def _serialize_surface_profile(self) -> dict[str, Any] | None:
        profile = self.robot.guardian.active_profile
        if profile is None:
            return None
        return {
            "id": profile.id,
            "name": profile.name,
            "baseline_ir": profile.baseline_ir,
            "std_dev_ir": profile.std_dev_ir,
            "cliff_threshold": profile.cliff_threshold,
            "min_contrast_ok": profile.min_contrast_ok,
            "sample_count": profile.sample_count,
            "calibrated_at": profile.calibrated_at,
        }

    def _safety_status_code(self, telemetry: RobotTelemetry | None) -> str:
        if telemetry is not None and telemetry.is_on_charger:
            return "on_charger"
        if self.robot.guardian.is_picked_up:
            return "picked_up"
        if self.robot.guardian.emergency_latched:
            return "emergency"
        profile = self.robot.guardian.active_profile
        if profile is None or not profile.min_contrast_ok:
            return "uncalibrated"
        return "ready"

    def build_snapshot_payload(self, locale: str | None = None) -> dict[str, Any]:
        active_locale = resolve_locale(locale or self.settings.get_str("locale"))
        telemetry = self.robot.latest_telemetry
        state = self.robot_state_repo.get()
        expressions = [
            {
                "name": name,
                "description": self.translator.t(rec.description_key, locale=active_locale),
            }
            for name, rec in self.oled_repo.list_enabled().items()
        ]
        editable_settings = {
            key: self.settings.get(key) for key in EDITABLE_SETTINGS_SPEC
        }
        return {
            "locale": active_locale,
            "robot_connected": self.robot.connected,
            "camera_enabled": self.robot.camera_enabled,
            "ir_light_mode": self.robot.ir_light_mode,
            "ir_light_on": self.robot.ir_light_on,
            "safety_state": self._safety_status_code(telemetry),
            "surface_profile": self._serialize_surface_profile(),
            "telemetry": self._serialize_telemetry(telemetry, active_locale),
            "map": self.robot.guardian.spatial_map.snapshot(),
            "oled": {
                "current": self.robot.oled.current_expression,
                "expressions": expressions,
            },
            "mood": {
                "mood": state.mood,
                "sarcasm_level": state.sarcasm_level,
                "energy_level": state.energy_level,
                "boredom_level": state.boredom_level,
            },
            "settings": editable_settings,
            "logs": self.logs.recent(limit=25),
        }

    def build_snapshot_envelope(self, locale: str | None = None) -> dict[str, Any]:
        return build_envelope("state_snapshot", self._next_seq(), self.build_snapshot_payload(locale))

    def _schedule(self, fn: Any, *args: Any) -> None:
        if self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(fn, *args)
        else:
            fn(*args)

    def _on_robot_telemetry_threadsafe(self, telemetry: RobotTelemetry) -> None:
        self._schedule(self._handle_telemetry_on_loop, telemetry)

    def _handle_telemetry_on_loop(self, telemetry: RobotTelemetry) -> None:
        now = time.monotonic()
        max_hz = max(1.0, float(self.settings.get("web.telemetry_hz")))
        if (now - self._last_telemetry_emit_mono) >= (1.0 / max_hz):
            self._last_telemetry_emit_mono = now
            active_locale = self.settings.get_str("locale")
            self.broadcast_event(
                "telemetry_update",
                {
                    "robot_connected": self.robot.connected,
                    "safety_state": self._safety_status_code(telemetry),
                    "ir_light_mode": self.robot.ir_light_mode,
                    "ir_light_on": self.robot.ir_light_on,
                    "telemetry": self._serialize_telemetry(telemetry, active_locale),
                },
            )

        current_rev = self.robot.guardian.spatial_map.revision
        if current_rev != self._last_map_revision:
            self._last_map_revision = current_rev
            self.broadcast_event("map_update", self.robot.guardian.spatial_map.snapshot())

    def _on_robot_camera_threadsafe(self, packet: CameraFramePacket) -> None:
        self._schedule(self._handle_camera_on_loop, packet)

    def _handle_camera_on_loop(self, packet: CameraFramePacket) -> None:
        now = time.monotonic()
        self._camera_fps_window.append(now)
        cutoff = now - 2.0
        self._camera_fps_window = [ts for ts in self._camera_fps_window if ts >= cutoff]
        fps = round(len(self._camera_fps_window) / 2.0, 1)

        encoded_b64 = base64.b64encode(packet.jpeg_bytes).decode("ascii")
        self.broadcast_camera(
            {
                "frame_seq": packet.frame_seq,
                "width": packet.width,
                "height": packet.height,
                "brightness": packet.brightness,
                "ir_light_on": packet.ir_light_on,
                "fps": fps,
                "jpeg_base64": encoded_b64,
            }
        )

    def _on_robot_disconnect_threadsafe(self, message: str) -> None:
        self._schedule(self._handle_disconnect_on_loop, message)

    def _handle_disconnect_on_loop(self, message: str) -> None:
        locale = self.settings.get_str("locale")
        self.broadcast_event(
            "safety_alert",
            {
                "action": "connection_lost",
                "message": message,
                "safety_state": self._safety_status_code(self.robot.latest_telemetry),
            },
        )
        self.broadcast_event("state_snapshot", self.build_snapshot_payload(locale))

    def _on_robot_reflex_threadsafe(self, directive: ReflexDirective) -> None:
        self._schedule(self._handle_reflex_on_loop, directive)

    def _handle_reflex_on_loop(self, directive: ReflexDirective) -> None:
        if directive.action not in (
            ReflexActionType.STOP_AND_RETREAT,
            ReflexActionType.STOP_PICKED_UP,
        ):
            return
        locale = self.settings.get_str("locale")
        message = (
            self.translator.t(directive.reason_key, locale=locale, **(directive.reason_params or {}))
            if directive.reason_key
            else directive.action.value
        )
        self.broadcast_event(
            "safety_alert",
            {
                "action": directive.action.value,
                "message": message,
                "oled_current": self.robot.oled.current_expression,
                "safety_state": self._safety_status_code(self.robot.latest_telemetry),
            },
        )
        self.broadcast_event("map_update", self.robot.guardian.spatial_map.snapshot())
        recent = self.logs.recent(limit=1)
        if recent:
            self.broadcast_event("log_entry", recent[0])

    async def handle_command(
        self,
        command: dict[str, Any],
        *,
        subscriber: SubscriberChannel | None = None,
    ) -> dict[str, Any]:
        """Procesa un comando enviado desde el navegador por WebSocket."""
        cmd_type = str(command.get("type", "")).strip()
        payload = command.get("payload") if isinstance(command.get("payload"), dict) else {}
        locale = subscriber.locale if subscriber is not None else self.settings.get_str("locale")

        if cmd_type == "ping":
            return build_envelope("pong", self._next_seq(), {"client_ts": payload.get("client_ts")})

        LOGGER.info("WS cmd recibido: %s %s", cmd_type, payload)

        if cmd_type == "request_snapshot":
            return self.build_snapshot_envelope(locale)

        if cmd_type == "set_locale":
            new_locale = resolve_locale(str(payload.get("locale", "")))
            self.settings.set("locale", new_locale)
            self.translator.locale = new_locale
            if subscriber is not None:
                subscriber.locale = new_locale
            return self.build_snapshot_envelope(new_locale)

        if cmd_type == "robot_connect":
            try:
                if not self.robot.connected:
                    await asyncio.to_thread(
                        self.robot.connect,
                        None,
                        enable_camera=True,
                        enable_watchdog=True,
                    )
                    self._record_and_broadcast_log(
                        "robot_connection",
                        self.translator.t("robot.connect.success", locale=locale),
                    )
                return self.broadcast_event("state_snapshot", self.build_snapshot_payload(locale))
            except RobotConnectionError as exc:
                return self._error_envelope(
                    "ROBOT_CONNECT_FAILED",
                    self.translator.t("robot.connect.failed", locale=locale, reason=str(exc)),
                )

        if cmd_type == "robot_disconnect":
            if self.robot.connected:
                await asyncio.to_thread(self.robot.disconnect)
                self._record_and_broadcast_log(
                    "robot_connection",
                    self.translator.t("robot.disconnected", locale=locale),
                )
            return self.broadcast_event("state_snapshot", self.build_snapshot_payload(locale))

        if cmd_type == "clear_emergency":
            self.robot.guardian.clear_emergency()
            msg = self.translator.t("web.map.emergency_cleared", locale=locale)
            self._record_and_broadcast_log("safety_recovery", msg)
            return self.broadcast_event("state_snapshot", self.build_snapshot_payload(locale))

        if cmd_type == "clear_map":
            self.robot.guardian.spatial_map.clear()
            self._last_map_revision = self.robot.guardian.spatial_map.revision
            msg = self.translator.t("web.map.cleared", locale=locale)
            self._record_and_broadcast_log("spatial_map", msg)
            self.broadcast_event("map_update", self.robot.guardian.spatial_map.snapshot())
            return build_envelope("ack", self._next_seq(), {"command": cmd_type, "message": msg})

        if cmd_type == "update_setting":
            key = str(payload.get("key", "")).strip()
            if key not in EDITABLE_SETTINGS_SPEC:
                return self._error_envelope(
                    "SETTING_NOT_ALLOWED",
                    self.translator.t("web.setting.not_allowed", locale=locale, key=key),
                )
            try:
                validated = validate_editable_setting(key, payload.get("value"))
            except ValueError as exc:
                return self._error_envelope("INVALID_SETTING_VALUE", str(exc))

            self.settings.set(key, validated)
            if key == "safety.cliff_margin_mm":
                self.robot.guardian.spatial_map.set_cliff_margin_mm(float(validated))
                self.broadcast_event("map_update", self.robot.guardian.spatial_map.snapshot())
            if key == "locale":
                self.translator.locale = str(validated)
            msg = self.translator.t("web.setting.updated", locale=locale, key=key, value=validated)
            self._record_and_broadcast_log("setting_updated", msg, {"key": key, "value": validated})
            return self.broadcast_event("state_snapshot", self.build_snapshot_payload(locale))

        # A partir de aquí, los comandos requieren a Cozmo conectado.
        if not self.robot.connected:
            return self._error_envelope(
                "ROBOT_NOT_CONNECTED",
                self.translator.t("web.robot.not_connected_error", locale=locale),
            )

        if cmd_type == "drive_step":
            return await self._handle_drive_step(payload, locale)

        if cmd_type == "drive_start":
            return await self._handle_drive_start(payload, locale)

        if cmd_type == "drive_stop":
            await asyncio.to_thread(self.robot.stop)
            return build_envelope("ack", self._next_seq(), {"command": "drive_stop"})

        if cmd_type == "set_head":
            angle = await asyncio.to_thread(
                self.robot.set_head_angle_deg, float(payload.get("angle_deg", 0.0))
            )
            return build_envelope("ack", self._next_seq(), {"command": cmd_type, "angle_deg": angle})

        if cmd_type == "set_lift":
            height = await asyncio.to_thread(
                self.robot.set_lift_height_mm, float(payload.get("height_mm", 32.0))
            )
            return build_envelope("ack", self._next_seq(), {"command": cmd_type, "height_mm": height})

        if cmd_type == "set_ir_light":
            try:
                mode = await asyncio.to_thread(
                    self.robot.set_ir_light_mode, str(payload.get("mode", "auto"))
                )
            except ValueError as exc:
                return self._error_envelope("INVALID_IR_MODE", str(exc))
            return self.broadcast_event("state_snapshot", self.build_snapshot_payload(locale))

        if cmd_type == "set_camera":
            enabled = bool(payload.get("enabled", True))
            await asyncio.to_thread(self.robot.enable_camera_stream, enabled)
            return self.broadcast_event("state_snapshot", self.build_snapshot_payload(locale))

        if cmd_type == "set_expression":
            name = str(payload.get("name", "")).strip()
            try:
                self.robot.oled.get_spec(name)
            except KeyError:
                return self._error_envelope(
                    "UNKNOWN_EXPRESSION",
                    self.translator.t("oled.expression.unknown", locale=locale, name=name),
                )
            # Coalescencia "último gesto gana": si llega otro clic mientras se envía uno,
            # nunca se pierde; el bucle envía de inmediato el último gesto solicitado.
            if self._oled_in_flight:
                self._pending_expression = name
                return build_envelope("ack", self._next_seq(), {"command": cmd_type, "queued": name})

            self._oled_in_flight = True
            next_name: str | None = name
            try:
                steps = max(1, self.settings.get_int("oled.interactive_transition_steps"))
                while next_name is not None:
                    current_target = next_name
                    self._pending_expression = None
                    await asyncio.to_thread(
                        self.robot.show_expression, current_target, transition_steps=steps
                    )
                    next_name = self._pending_expression
            finally:
                self._oled_in_flight = False
            return self.broadcast_event(
                "oled_update", {"current": self.robot.oled.current_expression}
            )

        if cmd_type == "blink":
            await asyncio.to_thread(self.robot.blink)
            return build_envelope("ack", self._next_seq(), {"command": cmd_type})

        if cmd_type == "calibrate_surface":
            profile_name = str(payload.get("profile_name", "escritorio_principal")).strip() or "escritorio_principal"
            samples = max(10, min(80, int(payload.get("samples", 30))))
            telemetry = self.robot.latest_telemetry
            if telemetry is not None and telemetry.is_on_charger:
                return self._error_envelope(
                    "ON_CHARGER",
                    self.translator.t("safety.calibration.on_charger", locale=locale),
                )
            try:
                outcome = await asyncio.to_thread(
                    self.robot.calibrate_current_surface,
                    profile_name,
                    sample_count=samples,
                    timeout_s=6.0,
                )
            except (TimeoutError, ValueError) as exc:
                return self._error_envelope("CALIBRATION_FAILED", str(exc))
            msg = self.translator.t(outcome.reason_key, locale=locale, **outcome.reason_params)
            self.broadcast_event("state_snapshot", self.build_snapshot_payload(locale))
            if not outcome.usable:
                return self._error_envelope("LOW_IR_CONTRAST", msg)
            return build_envelope("ack", self._next_seq(), {"command": cmd_type, "message": msg})

        return self._error_envelope(
            "INVALID_COMMAND",
            self.translator.t("web.command.invalid", locale=locale, command=cmd_type),
        )

    async def _handle_drive_start(self, payload: dict[str, Any], locale: str) -> dict[str, Any]:
        direction = str(payload.get("direction", "stop")).strip().lower()
        if direction == "stop":
            await asyncio.to_thread(self.robot.stop)
            return build_envelope("ack", self._next_seq(), {"command": "drive_stop"})

        max_speed = self.settings.get_float("safety.max_drive_speed_mmps")
        turn_speed = min(max_speed, self.settings.get_float("web.turn_speed_mmps"))
        lease_s = self.settings.get_float("web.hold_drive_lease_s")

        if direction == "forward":
            l_spd, r_spd = max_speed, max_speed
        elif direction == "backward":
            l_spd, r_spd = -max_speed, -max_speed
        elif direction == "left":
            l_spd, r_spd = -turn_speed, turn_speed
        elif direction == "right":
            l_spd, r_spd = turn_speed, -turn_speed
        else:
            return self._error_envelope(
                "INVALID_DIRECTION",
                self.translator.t("web.command.invalid", locale=locale, command=direction),
            )

        outcome = await asyncio.to_thread(
            self.robot.start_continuous_drive, l_spd, r_spd, lease_s=lease_s
        )
        if not outcome.executed:
            msg = outcome.message or self.translator.t("safety.emergency_active", locale=locale)
            self.broadcast_event(
                "safety_alert",
                {
                    "action": "drive_blocked",
                    "message": msg,
                    "safety_state": self._safety_status_code(self.robot.latest_telemetry),
                },
            )
            return self._error_envelope("DRIVE_BLOCKED", msg)

        return build_envelope(
            "ack",
            self._next_seq(),
            {
                "command": "drive_start",
                "direction": direction,
                "lwheel_speed_mmps": outcome.validation.lwheel_speed_mmps,
                "rwheel_speed_mmps": outcome.validation.rwheel_speed_mmps,
            },
        )

    async def _handle_drive_step(self, payload: dict[str, Any], locale: str) -> dict[str, Any]:
        direction = str(payload.get("direction", "stop")).strip().lower()
        if direction == "stop":
            await asyncio.to_thread(self.robot.stop)
            return build_envelope("ack", self._next_seq(), {"command": "drive_step", "direction": "stop"})

        # Evita apilar comandos de conducción si ya hay un paso en curso.
        if self._drive_in_flight:
            return build_envelope("ack", self._next_seq(), {"command": "drive_step", "skipped": True})

        max_speed = self.settings.get_float("safety.max_drive_speed_mmps")
        step_dur = self.settings.get_float("web.step_drive_duration_s")
        turn_speed = min(max_speed, self.settings.get_float("web.turn_speed_mmps"))
        turn_dur = self.settings.get_float("web.turn_duration_s")

        if direction == "forward":
            l_spd, r_spd, dur = max_speed, max_speed, step_dur
        elif direction == "backward":
            l_spd, r_spd, dur = -max_speed, -max_speed, step_dur
        elif direction == "left":
            l_spd, r_spd, dur = -turn_speed, turn_speed, turn_dur
        elif direction == "right":
            l_spd, r_spd, dur = turn_speed, -turn_speed, turn_dur
        else:
            return self._error_envelope(
                "INVALID_DIRECTION",
                self.translator.t("web.command.invalid", locale=locale, command=direction),
            )

        self._drive_in_flight = True
        try:
            outcome = await asyncio.to_thread(self.robot.safe_drive, l_spd, r_spd, dur)
        finally:
            self._drive_in_flight = False
        if not outcome.executed:
            msg = outcome.message or self.translator.t("safety.emergency_active", locale=locale)
            self.broadcast_event(
                "safety_alert",
                {
                    "action": "drive_blocked",
                    "message": msg,
                    "safety_state": self._safety_status_code(self.robot.latest_telemetry),
                },
            )
            return self._error_envelope("DRIVE_BLOCKED", msg)

        return build_envelope(
            "ack",
            self._next_seq(),
            {
                "command": "drive_step",
                "direction": direction,
                "lwheel_speed_mmps": outcome.validation.lwheel_speed_mmps,
                "rwheel_speed_mmps": outcome.validation.rwheel_speed_mmps,
            },
        )

    def _record_and_broadcast_log(
        self, event_type: str, summary: str, payload: dict[str, Any] | None = None
    ) -> None:
        self.logs.record(event_type=event_type, source="web_panel", summary=summary, payload=payload)
        recent = self.logs.recent(limit=1)
        if recent:
            self.broadcast_event("log_entry", recent[0])

    def _error_envelope(self, code: str, message: str) -> dict[str, Any]:
        return build_envelope("error", self._next_seq(), {"code": code, "message": message})
