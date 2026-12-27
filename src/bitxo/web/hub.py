"""Hub central WebSocket con backpressure, ACL por comando, audio y luces RGB."""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from bitxo.auth import AuthPrincipal, AuthService
from bitxo.autonomy import AutonomyEngine
from bitxo.db.repositories import (
    InteractionLogRepository,
    OledExpressionRepository,
    RobotStateRepository,
    SettingsRepository,
)
from bitxo.i18n import Translator, format_number, resolve_locale
from bitxo.robot import (
    BACKPACK_LIGHT_PRESETS,
    SFX_DEFINITIONS,
    AudioUnavailableError,
    BitxoRobotClient,
    CameraFramePacket,
    CozmoWifiMonitor,
    PyCozmoTransport,
    ReflexActionType,
    ReflexDirective,
    RobotConnectionError,
    RobotTelemetry,
    parse_hex_color,
)
from bitxo.web.protocol import (
    EDITABLE_SETTINGS_SPEC,
    WS_COMMAND_PERMISSIONS,
    build_envelope,
    validate_editable_setting,
)

LOGGER = logging.getLogger(__name__)


@dataclass
class SubscriberChannel:
    """Canal acotado por cliente WebSocket (evita colas ilimitadas en Raspberry Pi 3B)."""

    subscriber_id: str
    locale: str = "es-419"
    principal: AuthPrincipal | None = None
    event_queue: asyncio.Queue[dict[str, Any]] = field(
        default_factory=lambda: asyncio.Queue(maxsize=32)
    )
    latest_camera_msg: dict[str, Any] | None = None
    camera_ready: asyncio.Event = field(default_factory=asyncio.Event)
    close_event: asyncio.Event = field(default_factory=asyncio.Event)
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

    def request_close(self) -> None:
        self.close_event.set()


class BitxoWebHub:
    """Orquesta robot, telemetría, cámara, audio, luces y suscriptores WebSocket con ACL."""

    def __init__(
        self,
        *,
        robot: BitxoRobotClient,
        settings: SettingsRepository,
        oled_repo: OledExpressionRepository,
        robot_state_repo: RobotStateRepository,
        logs: InteractionLogRepository,
        translator: Translator,
        auth: AuthService | None = None,
        autonomy: AutonomyEngine | None = None,
        wifi_monitor: CozmoWifiMonitor | None = None,
    ) -> None:
        self.robot = robot
        self.settings = settings
        self.oled_repo = oled_repo
        self.robot_state_repo = robot_state_repo
        self.logs = logs
        self.translator = translator
        self.auth = auth
        self.autonomy = autonomy
        self.wifi_monitor = wifi_monitor or CozmoWifiMonitor()
        self._explicit_wifi_monitor = wifi_monitor is not None
        self._last_wifi_dict: dict[str, Any] | None = None
        self._last_wifi_emit_mono: float = 0.0
        self._wifi_probe_in_flight: bool = False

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
        if self.autonomy is not None:
            self.robot.set_button_callback(self.autonomy.on_button_event)
            self.autonomy.set_callbacks(
                on_state=self._on_autonomy_state_threadsafe,
                on_episode=self._on_autonomy_episode_threadsafe,
                on_auto_connect=self._on_autonomy_auto_connect_threadsafe,
            )

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def register_subscriber(
        self,
        subscriber_id: str,
        locale: str | None = None,
        *,
        principal: AuthPrincipal | None = None,
    ) -> SubscriberChannel:
        channel = SubscriberChannel(
            subscriber_id=subscriber_id,
            locale=resolve_locale(locale or self.translator.locale),
            principal=principal,
        )
        self._subscribers[subscriber_id] = channel
        return channel

    def unregister_subscriber(self, subscriber_id: str) -> None:
        self._subscribers.pop(subscriber_id, None)

    def disconnect_user_sessions(
        self,
        user_id: int | None = None,
        *,
        session_id: int | None = None,
    ) -> int:
        """Cierra de inmediato todos los WebSockets asociados a un usuario o sesión revocada."""
        closed = 0
        for sub in list(self._subscribers.values()):
            p = sub.principal
            if p is None:
                continue
            if session_id is not None and p.session_id == session_id:
                sub.request_close()
                closed += 1
            elif user_id is not None and p.user_id == user_id:
                sub.request_close()
                closed += 1
        return closed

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

    def _serialize_audio(self, locale: str) -> dict[str, Any]:
        voice = self.settings.get_str("audio.tts_voice")
        return {
            "mode": self.robot.audio_mode,
            "volume": self.robot.audio_volume,
            "piper_available": self.robot.audio_engine.is_piper_available(voice),
            "sfx": [
                {
                    "code": item.code,
                    "label": self.translator.t(item.i18n_name_key, locale=locale),
                    "duration_s": item.duration_s,
                }
                for item in SFX_DEFINITIONS.values()
            ],
        }

    def _serialize_lights(self, locale: str) -> dict[str, Any]:
        current = self.robot.backpack_light
        return {
            "current": current.code,
            "hex": current.hex_color,
            "pulsing": current.is_pulsing,
            "presets": [
                {
                    "code": spec.code,
                    "label": self.translator.t(spec.i18n_name_key, locale=locale),
                    "hex": spec.hex_color,
                    "pulsing": spec.is_pulsing,
                }
                for spec in BACKPACK_LIGHT_PRESETS.values()
            ],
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

    def build_snapshot_payload(
        self,
        locale: str | None = None,
        *,
        principal: AuthPrincipal | None = None,
    ) -> dict[str, Any]:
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
            "auth": principal.to_public_dict() if principal is not None else None,
            "robot_connected": self.robot.connected,
            "wifi_link": self.wifi_monitor.snapshot().to_dict(),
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
            "audio": self._serialize_audio(active_locale),
            "lights": self._serialize_lights(active_locale),
            "autonomy": (
                self.autonomy.build_state_payload(locale=active_locale)
                if self.autonomy is not None
                else None
            ),
            "mood": {
                "mood": state.mood,
                "sarcasm_level": state.sarcasm_level,
                "energy_level": state.energy_level,
                "boredom_level": state.boredom_level,
            },
            "settings": editable_settings,
            "logs": self.logs.recent(limit=25),
        }

    def build_snapshot_envelope(
        self,
        locale: str | None = None,
        *,
        principal: AuthPrincipal | None = None,
    ) -> dict[str, Any]:
        return build_envelope(
            "state_snapshot",
            self._next_seq(),
            self.build_snapshot_payload(locale, principal=principal),
        )

    def _schedule(self, fn: Any, *args: Any) -> None:
        if self._loop is not None and self._loop.is_running():
            self._loop.call_soon_threadsafe(fn, *args)
        else:
            fn(*args)

    def _on_robot_telemetry_threadsafe(self, telemetry: RobotTelemetry) -> None:
        if self.autonomy is not None:
            self.autonomy.on_telemetry(telemetry)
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
        if self.autonomy is not None:
            self.autonomy.on_camera_frame(packet)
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
        if self.autonomy is not None and directive.action in (
            ReflexActionType.STOP_AND_RETREAT,
            ReflexActionType.STOP_PICKED_UP,
        ):
            self.autonomy.notify_safety_reflex(directive.action.value)
        self._schedule(self._handle_reflex_on_loop, directive)

    def _on_autonomy_state_threadsafe(self, payload: dict[str, Any]) -> None:
        self._schedule(self._handle_autonomy_state_on_loop, payload)

    def _handle_autonomy_state_on_loop(self, payload: dict[str, Any]) -> None:
        self.broadcast_event("autonomy_update", payload)
        self._maybe_broadcast_wifi_status()

    def _maybe_broadcast_wifi_status(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - self._last_wifi_emit_mono) < 4.0:
            return
        if self._wifi_probe_in_flight:
            return
        self._last_wifi_emit_mono = now
        if self._loop is not None and self._loop.is_running():
            self._wifi_probe_in_flight = True
            self._loop.create_task(self._probe_and_broadcast_wifi_async(force=force))
            return
        current = self.wifi_monitor.snapshot(force=force).to_dict()
        if force or current != self._last_wifi_dict:
            self._last_wifi_dict = current
            self.broadcast_event("wifi_update", current)

    async def _probe_and_broadcast_wifi_async(self, *, force: bool = False) -> None:
        try:
            current = (await asyncio.to_thread(self.wifi_monitor.snapshot, force=force)).to_dict()
            if force or current != self._last_wifi_dict:
                self._last_wifi_dict = current
                self.broadcast_event("wifi_update", current)
        finally:
            self._wifi_probe_in_flight = False

    def _on_autonomy_episode_threadsafe(self, payload: dict[str, Any]) -> None:
        self._schedule(self._handle_autonomy_episode_on_loop, payload)

    def _handle_autonomy_episode_on_loop(self, payload: dict[str, Any]) -> None:
        locale = self.settings.get_str("locale")
        self.broadcast_event("episode_recorded", payload)
        self.broadcast_event("oled_update", {"current": self.robot.oled.current_expression})
        self.broadcast_event("lights_update", self._serialize_lights(locale))

    def _on_autonomy_auto_connect_threadsafe(self) -> None:
        self._schedule(self._handle_autonomy_auto_connect_on_loop)

    def _handle_autonomy_auto_connect_on_loop(self) -> None:
        locale = self.settings.get_str("locale")
        self.broadcast_event("state_snapshot", self.build_snapshot_payload(locale))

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

    def _check_ws_permission(
        self,
        cmd_type: str,
        principal: AuthPrincipal | None,
        locale: str,
    ) -> dict[str, Any] | None:
        """Valida ACL en servidor por comando WebSocket (denegación por defecto)."""
        if self.auth is None and principal is None:
            return None
        required = WS_COMMAND_PERMISSIONS.get(cmd_type)
        if required is None:
            return self._error_envelope(
                "INVALID_COMMAND",
                self.translator.t("web.command.invalid", locale=locale, command=cmd_type),
            )
        if principal is None or not principal.has_permission(required):
            return self._error_envelope(
                "FORBIDDEN",
                self.translator.t("web.auth.forbidden", locale=locale, permission=required),
            )
        return None

    async def handle_command(
        self,
        command: dict[str, Any],
        *,
        subscriber: SubscriberChannel | None = None,
        principal: AuthPrincipal | None = None,
    ) -> dict[str, Any]:
        """Procesa un comando enviado desde el navegador por WebSocket aplicando ACL."""
        cmd_type = str(command.get("type", "")).strip()
        payload = command.get("payload") if isinstance(command.get("payload"), dict) else {}
        locale = subscriber.locale if subscriber is not None else self.settings.get_str("locale")
        active_principal = principal or (subscriber.principal if subscriber is not None else None)

        acl_err = self._check_ws_permission(cmd_type, active_principal, locale)
        if acl_err is not None:
            return acl_err

        if cmd_type == "ping":
            return build_envelope("pong", self._next_seq(), {"client_ts": payload.get("client_ts")})

        LOGGER.info(
            "WS cmd recibido [%s]: %s %s",
            active_principal.username if active_principal else "local",
            cmd_type,
            payload,
        )

        if cmd_type == "request_snapshot":
            return self.build_snapshot_envelope(locale, principal=active_principal)

        if cmd_type == "set_locale":
            new_locale = resolve_locale(str(payload.get("locale", "")))
            self.settings.set("locale", new_locale)
            self.translator.locale = new_locale
            if subscriber is not None:
                subscriber.locale = new_locale
            return self.build_snapshot_envelope(new_locale, principal=active_principal)

        # Preempción manual L1 (<50 ms): lease completo en control físico y corto (4 s) en SFX/luces.
        if self.autonomy is not None:
            if cmd_type in (
                "drive_step",
                "drive_start",
                "drive_stop",
                "set_head",
                "set_lift",
                "set_expression",
                "blink",
                "calibrate_surface",
            ):
                self.autonomy.notify_manual_interaction(cmd_type)
            elif cmd_type in (
                "play_sfx",
                "speak_tts",
                "set_backpack_preset",
                "set_backpack_rgb",
            ):
                self.autonomy.notify_manual_interaction(cmd_type, lease_s=4.0)

        if cmd_type == "set_autonomy_mode":
            if self.autonomy is None:
                return self._error_envelope(
                    "AUTONOMY_UNAVAILABLE",
                    self.translator.t("autonomy.error.unavailable", locale=locale),
                )
            try:
                snap = await asyncio.to_thread(
                    self.autonomy.set_mode, str(payload.get("mode", "companion"))
                )
            except ValueError as exc:
                return self._error_envelope("INVALID_AUTONOMY_MODE", str(exc))
            self._record_and_broadcast_log(
                "autonomy_mode",
                self.translator.t(
                    "autonomy.log.mode_changed",
                    locale=locale,
                    mode=snap["arbitrator"]["mode"],
                ),
                {"mode": snap["arbitrator"]["mode"]},
            )
            self.broadcast_event("oled_update", {"current": self.robot.oled.current_expression})
            self.broadcast_event("lights_update", self._serialize_lights(locale))
            return self.broadcast_event("autonomy_update", self.autonomy.build_state_payload(locale))

        if cmd_type == "set_autonomy_enabled":
            if self.autonomy is None:
                return self._error_envelope(
                    "AUTONOMY_UNAVAILABLE",
                    self.translator.t("autonomy.error.unavailable", locale=locale),
                )
            enabled = bool(payload.get("enabled", True))
            await asyncio.to_thread(self.autonomy.set_enabled, enabled)
            self._record_and_broadcast_log(
                "autonomy_toggle",
                self.translator.t(
                    "autonomy.log.enabled" if enabled else "autonomy.log.paused",
                    locale=locale,
                ),
                {"enabled": enabled},
            )
            return self.broadcast_event("autonomy_update", self.autonomy.build_state_payload(locale))

        if cmd_type == "autonomy_release_manual":
            if self.autonomy is None:
                return self._error_envelope(
                    "AUTONOMY_UNAVAILABLE",
                    self.translator.t("autonomy.error.unavailable", locale=locale),
                )
            await asyncio.to_thread(self.autonomy.release_manual_override)
            return self.broadcast_event("autonomy_update", self.autonomy.build_state_payload(locale))

        if cmd_type == "autonomy_feedback":
            if self.autonomy is None:
                return self._error_envelope(
                    "AUTONOMY_UNAVAILABLE",
                    self.translator.t("autonomy.error.unavailable", locale=locale),
                )
            try:
                ep_id = int(payload.get("episode_id", 0))
                fb = str(payload.get("feedback", "")).strip()
                updated = await asyncio.to_thread(self.autonomy.record_feedback, ep_id, fb)
            except (TypeError, ValueError, KeyError) as exc:
                return self._error_envelope("INVALID_FEEDBACK", str(exc))
            self._record_and_broadcast_log(
                "autonomy_feedback",
                self.translator.t(
                    "autonomy.log.feedback_recorded",
                    locale=locale,
                    feedback=fb,
                    episode_id=updated.id,
                ),
                {"episode_id": updated.id, "feedback": fb, "reward_score": updated.reward_score},
            )
            if fb == "focus_now":
                self.broadcast_event("oled_update", {"current": self.robot.oled.current_expression})
                self.broadcast_event("lights_update", self._serialize_lights(locale))
            return self.broadcast_event("autonomy_update", self.autonomy.build_state_payload(locale))

        if cmd_type == "autonomy_trigger_nudge":
            if self.autonomy is None:
                return self._error_envelope(
                    "AUTONOMY_UNAVAILABLE",
                    self.translator.t("autonomy.error.unavailable", locale=locale),
                )
            if not self.robot.connected:
                return self._error_envelope(
                    "ROBOT_NOT_CONNECTED",
                    self.translator.t("web.robot.not_connected_error", locale=locale),
                )
            ep = await asyncio.to_thread(self.autonomy.trigger_manual_nudge)
            if ep is None:
                return self._error_envelope(
                    "AUTONOMY_BLOCKED",
                    self.translator.t("autonomy.error.blocked", locale=locale),
                )
            return self.broadcast_event("autonomy_update", self.autonomy.build_state_payload(locale))

        if cmd_type == "start_routine":
            if self.autonomy is None:
                return self._error_envelope(
                    "AUTONOMY_UNAVAILABLE",
                    self.translator.t("autonomy.error.unavailable", locale=locale),
                )
            if not self.robot.connected:
                return self._error_envelope(
                    "ROBOT_NOT_CONNECTED",
                    self.translator.t("web.robot.not_connected_error", locale=locale),
                )
            routine_code = str(payload.get("routine", "")).strip()
            try:
                ep = await asyncio.to_thread(
                    self.autonomy.start_routine, routine_code, trigger_reason="manual_routine"
                )
            except ValueError as exc:
                return self._error_envelope("INVALID_ROUTINE", str(exc))
            if ep is None:
                return self._error_envelope(
                    "AUTONOMY_BLOCKED",
                    self.translator.t("autonomy.error.blocked", locale=locale),
                )
            return self.broadcast_event("autonomy_update", self.autonomy.build_state_payload(locale))

        if cmd_type == "robot_connect":
            if self.autonomy is not None:
                self.autonomy.clear_manual_disconnect()
            check_wifi = self._explicit_wifi_monitor or isinstance(
                self.robot.transport, PyCozmoTransport
            )
            if check_wifi:
                wifi = await asyncio.to_thread(self.wifi_monitor.snapshot, force=True)
                self._last_wifi_dict = wifi.to_dict()
                self.broadcast_event("wifi_update", self._last_wifi_dict)
                if wifi.status == "disconnected":
                    return self._error_envelope(
                        "WIFI_DISCONNECTED",
                        self.translator.t(
                            "robot.connect.wifi_disconnected",
                            locale=locale,
                            interface=wifi.interface,
                        ),
                    )
                if wifi.status == "associating":
                    return self._error_envelope(
                        "WIFI_ASSOCIATING",
                        self.translator.t(
                            "robot.connect.wifi_associating",
                            locale=locale,
                            interface=wifi.interface,
                        ),
                    )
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
                return self.broadcast_event(
                    "state_snapshot", self.build_snapshot_payload(locale, principal=active_principal)
                )
            except RobotConnectionError as exc:
                return self._error_envelope(
                    "ROBOT_CONNECT_FAILED",
                    self.translator.t("robot.connect.failed", locale=locale, reason=str(exc)),
                )

        if cmd_type == "robot_disconnect":
            if self.autonomy is not None:
                self.autonomy.mark_manual_disconnect()
            if self.robot.connected:
                await asyncio.to_thread(self.robot.disconnect)
                self._record_and_broadcast_log(
                    "robot_connection",
                    self.translator.t("robot.disconnected", locale=locale),
                )
            return self.broadcast_event(
                "state_snapshot", self.build_snapshot_payload(locale, principal=active_principal)
            )

        if cmd_type == "clear_emergency":
            self.robot.guardian.clear_emergency()
            if self.robot.connected:
                await asyncio.to_thread(self.robot.restore_visual_state)
            msg = self.translator.t("web.map.emergency_cleared", locale=locale)
            self._record_and_broadcast_log("safety_recovery", msg)
            return self.broadcast_event(
                "state_snapshot", self.build_snapshot_payload(locale, principal=active_principal)
            )

        if cmd_type == "clear_map":
            self.robot.guardian.spatial_map.clear()
            self._last_map_revision = self.robot.guardian.spatial_map.revision
            msg = self.translator.t("web.map.cleared", locale=locale)
            self._record_and_broadcast_log("spatial_map", msg)
            self.broadcast_event("map_update", self.robot.guardian.spatial_map.snapshot())
            return build_envelope("ack", self._next_seq(), {"command": cmd_type, "message": msg})

        if cmd_type == "set_audio_volume":
            try:
                volume = await asyncio.to_thread(
                    self.robot.set_audio_volume, int(payload.get("volume", 65))
                )
            except (TypeError, ValueError) as exc:
                return self._error_envelope("INVALID_AUDIO_VOLUME", str(exc))
            return self.broadcast_event("audio_update", self._serialize_audio(locale))

        if cmd_type == "set_audio_mode":
            try:
                await asyncio.to_thread(
                    self.robot.set_audio_mode, str(payload.get("mode", "all"))
                )
            except ValueError as exc:
                return self._error_envelope("INVALID_AUDIO_MODE", str(exc))
            return self.broadcast_event("audio_update", self._serialize_audio(locale))

        if cmd_type == "set_backpack_preset":
            try:
                await asyncio.to_thread(
                    self.robot.set_backpack_preset, str(payload.get("preset", "idle_blue"))
                )
            except KeyError as exc:
                return self._error_envelope("UNKNOWN_LIGHT_PRESET", str(exc))
            return self.broadcast_event("lights_update", self._serialize_lights(locale))

        if cmd_type == "set_backpack_rgb":
            try:
                if "hex" in payload:
                    r, g, b = parse_hex_color(str(payload["hex"]))
                else:
                    r = int(payload.get("r", 0))
                    g = int(payload.get("g", 0))
                    b = int(payload.get("b", 0))
                pulse = bool(payload.get("pulse", False))
                await asyncio.to_thread(self.robot.set_backpack_rgb, r, g, b, pulse=pulse)
            except (TypeError, ValueError) as exc:
                return self._error_envelope("INVALID_RGB_COLOR", str(exc))
            return self.broadcast_event("lights_update", self._serialize_lights(locale))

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
            elif key == "audio.volume":
                await asyncio.to_thread(self.robot.set_audio_volume, int(validated))
            elif key == "audio.mode":
                await asyncio.to_thread(self.robot.set_audio_mode, str(validated))
            elif key == "lights.backpack_preset":
                await asyncio.to_thread(self.robot.set_backpack_preset, str(validated))
            elif key.startswith("autonomy.") and self.autonomy is not None:
                if key == "autonomy.mode":
                    await asyncio.to_thread(self.autonomy.set_mode, str(validated))
                else:
                    self.autonomy.refresh_settings()
            elif key == "locale":
                self.translator.locale = str(validated)
            msg = self.translator.t("web.setting.updated", locale=locale, key=key, value=validated)
            self._record_and_broadcast_log("setting_updated", msg, {"key": key, "value": validated})
            return self.broadcast_event(
                "state_snapshot", self.build_snapshot_payload(locale, principal=active_principal)
            )

        # A partir de aquí, los comandos requieren a Cozmo conectado.
        if not self.robot.connected:
            return self._error_envelope(
                "ROBOT_NOT_CONNECTED",
                self.translator.t("web.robot.not_connected_error", locale=locale),
            )

        if cmd_type == "play_sfx":
            effect = str(payload.get("effect", "")).strip()
            try:
                played = await asyncio.to_thread(self.robot.play_sfx, effect, force=True)
            except KeyError:
                return self._error_envelope(
                    "UNKNOWN_SFX",
                    self.translator.t("audio.sfx.unknown", locale=locale, name=effect),
                )
            except AudioUnavailableError as exc:
                return self._error_envelope("AUDIO_UNAVAILABLE", str(exc))
            return build_envelope(
                "ack", self._next_seq(), {"command": cmd_type, "effect": effect, "played": played}
            )

        if cmd_type == "speak_tts":
            text = str(payload.get("text", "")).strip()
            try:
                played = await asyncio.to_thread(self.robot.speak_tts, text)
            except (ValueError, AudioUnavailableError) as exc:
                return self._error_envelope("TTS_UNAVAILABLE", str(exc))
            return build_envelope("ack", self._next_seq(), {"command": cmd_type, "played": played})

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
                await asyncio.to_thread(
                    self.robot.set_ir_light_mode, str(payload.get("mode", "auto"))
                )
            except ValueError as exc:
                return self._error_envelope("INVALID_IR_MODE", str(exc))
            return self.broadcast_event(
                "state_snapshot", self.build_snapshot_payload(locale, principal=active_principal)
            )

        if cmd_type == "set_camera":
            enabled = bool(payload.get("enabled", True))
            await asyncio.to_thread(self.robot.enable_camera_stream, enabled)
            return self.broadcast_event(
                "state_snapshot", self.build_snapshot_payload(locale, principal=active_principal)
            )

        if cmd_type == "set_expression":
            name = str(payload.get("name", "")).strip()
            try:
                self.robot.oled.get_spec(name)
            except KeyError:
                return self._error_envelope(
                    "UNKNOWN_EXPRESSION",
                    self.translator.t("oled.expression.unknown", locale=locale, name=name),
                )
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
            self.broadcast_event(
                "state_snapshot", self.build_snapshot_payload(locale, principal=active_principal)
            )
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
