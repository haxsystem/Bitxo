"""Motor autónomo determinista y ciclo de vida headless (Fases 1-3)."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from bitxo.autonomy.arbitrator import ControlArbitrator, ControlLevel, VALID_AUTONOMY_MODES
from bitxo.autonomy.explorer import DeskExplorer
from bitxo.autonomy.homeostasis import HomeostaticEngine
from bitxo.autonomy.perception import PresenceMotionDetector
from bitxo.autonomy.routines import (
    VALID_ROUTINES,
    RoutineOutcome,
    run_breathing_446,
    run_eye_rest_20s,
    run_high_five_lift,
    run_stretch_dance,
)
from bitxo.autonomy.signals import (
    ButtonSignalDetector,
    LiftTouchDetector,
    SignalEvent,
    VisualSignalDetector,
)
from bitxo.db.repositories import (
    AutonomyStateRepository,
    BehaviorEpisodeRecord,
    BehaviorEpisodeRepository,
    InteractionLogRepository,
    RobotStateRepository,
    SettingsRepository,
    TelemetrySampleRepository,
)
from bitxo.i18n import Translator
from bitxo.robot import (
    BitxoRobotClient,
    CameraFramePacket,
    CozmoWifiMonitor,
    PyCozmoTransport,
    RobotConnectionError,
    RobotTelemetry,
)

LOGGER = logging.getLogger(__name__)

# Mapeo de luz ambiental por modo operativo (claves existentes en BACKPACK_LIGHT_PRESETS).
MODE_AMBIENT_LIGHTS: dict[str, str] = {
    "companion": "idle_blue",
    "focus": "focus_indigo",
    "play": "happy_green",
    "manual_only": "idle_blue",
}

VALID_LIFECYCLE_STATES: tuple[str, ...] = (
    "offline",
    "charging",
    "awaiting_signal",
    "active",
)


class AutonomyEngine:
    """Orquesta ciclo de vida headless, señales físicas, exploración segura, rutinas y BD."""

    def __init__(
        self,
        *,
        robot: BitxoRobotClient,
        settings: SettingsRepository,
        autonomy_state_repo: AutonomyStateRepository,
        telemetry_repo: TelemetrySampleRepository,
        episodes_repo: BehaviorEpisodeRepository,
        robot_state_repo: RobotStateRepository,
        logs: InteractionLogRepository,
        translator: Translator,
        wifi_monitor: CozmoWifiMonitor | None = None,
    ) -> None:
        self.robot = robot
        self.settings = settings
        self.autonomy_state_repo = autonomy_state_repo
        self.telemetry_repo = telemetry_repo
        self.episodes_repo = episodes_repo
        self.robot_state_repo = robot_state_repo
        self.logs = logs
        self.translator = translator
        self._wifi_monitor = wifi_monitor

        persisted = self.autonomy_state_repo.get()
        configured_mode = self.settings.get_str("autonomy.mode")
        initial_mode = (
            persisted.mode
            if persisted.mode in VALID_AUTONOMY_MODES
            else (configured_mode if configured_mode in VALID_AUTONOMY_MODES else "companion")
        )
        initial_enabled = bool(persisted.enabled and bool(self.settings.get("autonomy.enabled")))

        self.arbitrator = ControlArbitrator(
            mode=initial_mode,
            enabled=initial_enabled,
            default_manual_lease_s=self.settings.get_float("autonomy.manual_override_cooldown_s"),
        )
        self.perception = PresenceMotionDetector(
            motion_threshold=self.settings.get_float("autonomy.motion_threshold"),
            presence_hold_s=self.settings.get_float("autonomy.presence_hold_s"),
            absence_greet_s=self.settings.get_float("autonomy.absence_greet_s"),
        )
        self.homeostasis = HomeostaticEngine(
            energy=persisted.energy,
            curiosity=persisted.curiosity,
            boredom=persisted.boredom,
            affinity=persisted.affinity,
            desk_fatigue_min=persisted.desk_fatigue_min,
        )
        self.button_detector = ButtonSignalDetector()
        self.visual_detector = VisualSignalDetector()
        self.lift_detector = LiftTouchDetector()
        self.explorer = DeskExplorer(robot)

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._on_state_callback: Callable[[dict[str, Any]], None] | None = None
        self._on_episode_callback: Callable[[dict[str, Any]], None] | None = None
        self._on_auto_connect_callback: Callable[[], None] | None = None

        now_mono = time.monotonic()
        self._last_tick_mono = now_mono
        self._last_micro_life_mono = 0.0
        self._last_initiative_mono = 0.0
        self._last_battery_drama_mono = 0.0
        self._last_charging_blink_mono = 0.0
        self._last_sample_mono = 0.0
        self._last_state_persist_mono = 0.0
        self._last_state_emit_mono = 0.0
        self._courtesy_pause_until = 0.0
        self._micro_life_index = 0
        self._scan_pose_index = 0
        self._play_cycle_index = 0
        self._pending_samples: list[dict[str, Any]] = []
        self._last_applied_ambient_mode: str | None = None
        self._last_charging_light: str | None = None
        self._active_episode_id: int | None = None
        self._latest_episode: BehaviorEpisodeRecord | None = None
        self._total_episodes = persisted.total_episodes
        self._helped_count = persisted.helped_count

        # Ciclo de vida headless y auto-conexión.
        self._lifecycle_state: str = "offline"
        self._await_signal_until: float = 0.0
        self._mode_entered_mono: float = now_mono
        self._surface_verified: bool = False
        self._manual_disconnect_hold: bool = False
        self._last_auto_connect_attempt_mono: float = 0.0
        self._auto_connect_backoff_s: float = max(
            2.0, self.settings.get_float("autonomy.auto_connect_retry_s")
        )
        self._last_signal: dict[str, Any] | None = None
        self._active_routine: str | None = None

        recent = self.episodes_repo.recent(limit=1)
        if recent:
            self._latest_episode = recent[0]

    def set_callbacks(
        self,
        *,
        on_state: Callable[[dict[str, Any]], None] | None = None,
        on_episode: Callable[[dict[str, Any]], None] | None = None,
        on_auto_connect: Callable[[], None] | None = None,
    ) -> None:
        self._on_state_callback = on_state
        self._on_episode_callback = on_episode
        self._on_auto_connect_callback = on_auto_connect

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._last_tick_mono = time.monotonic()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="bitxo-autonomy",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.5)
        self._thread = None
        self.flush_telemetry_samples()
        self._persist_state()

    def refresh_settings(self) -> None:
        """Aplica cambios dinámicos de settings sin reiniciar el motor."""
        self.arbitrator.set_default_manual_lease_s(
            self.settings.get_float("autonomy.manual_override_cooldown_s")
        )
        self.perception.configure(
            motion_threshold=self.settings.get_float("autonomy.motion_threshold"),
            presence_hold_s=self.settings.get_float("autonomy.presence_hold_s"),
            absence_greet_s=self.settings.get_float("autonomy.absence_greet_s"),
        )
        self._auto_connect_backoff_s = max(
            2.0, self.settings.get_float("autonomy.auto_connect_retry_s")
        )

    def mark_manual_disconnect(self) -> None:
        """Evita reconexión automática inmediata cuando el usuario pulsa Desconectar en web."""
        with self._lock:
            self._manual_disconnect_hold = True
            self._lifecycle_state = "offline"
            self._surface_verified = False

    def clear_manual_disconnect(self) -> None:
        with self._lock:
            self._manual_disconnect_hold = False
            self._auto_connect_backoff_s = max(
                2.0, self.settings.get_float("autonomy.auto_connect_retry_s")
            )

    def notify_manual_interaction(
        self,
        source: str,
        *,
        lease_s: float | None = None,
    ) -> float:
        """Preempta autonomía en <50 ms ante cualquier acción manual del usuario."""
        latency_ms = self.arbitrator.request_manual_override(source, lease_s=lease_s)
        self.perception.record_user_activity()
        self.homeostasis.on_manual_interaction()
        self._emit_state(force=True)
        return latency_ms

    def notify_safety_reflex(self, reason: str) -> float:
        """Congela autonomía inmediatamente (L0) ante abismo o levantamiento."""
        latency_ms = self.arbitrator.notify_safety_reflex(reason, hold_s=4.5)
        self._emit_state(force=True)
        return latency_ms

    def on_telemetry(self, telemetry: RobotTelemetry) -> None:
        """Recibe telemetría a 30 Hz para detección instantánea de toque en brazo levantado."""
        if self.lift_detector.is_armed:
            sig = self.lift_detector.process_lift_height(telemetry.lift_height_mm)
            if sig is not None:
                self._record_signal_meta(sig)

    def on_button_event(self, pressed: bool, *, now: float | None = None) -> SignalEvent | None:
        """Recibe eventos físicos del botón del lomo de Cozmo."""
        if not bool(self.settings.get("signals.enabled")):
            return None
        sig = self.button_detector.on_button(pressed, now=now)
        if sig is not None:
            threading.Thread(
                target=self.handle_physical_signal,
                args=(sig,),
                name="bitxo-signal-btn",
                daemon=True,
            ).start()
        return sig

    def on_camera_frame(self, packet: CameraFramePacket) -> None:
        """Alimenta detector de presencia y gestos visuales sin panel web."""
        telemetry = self.robot.latest_telemetry
        recent_actuator = (time.monotonic() - self.robot.last_actuator_move_mono) < 0.9
        robot_moving = recent_actuator
        if not robot_moving and telemetry is not None:
            robot_moving = (
                abs(telemetry.lwheel_speed_mmps) > 2.0
                or abs(telemetry.rwheel_speed_mmps) > 2.0
                or abs(telemetry.gyro_x) > 0.25
                or abs(telemetry.gyro_y) > 0.25
                or abs(telemetry.gyro_z) > 0.25
            )
        self.perception.process_frame(
            packet.gray_small,
            brightness=packet.brightness,
            robot_moving=robot_moving,
        )
        if (
            bool(self.settings.get("signals.enabled"))
            and self._lifecycle_state in ("awaiting_signal", "active")
            and self._active_routine is None
        ):
            sig = self.visual_detector.process_frame(
                packet.gray_small,
                brightness=packet.brightness,
                robot_moving=robot_moving,
            )
            if sig is not None:
                threading.Thread(
                    target=self.handle_physical_signal,
                    args=(sig,),
                    name="bitxo-signal-cam",
                    daemon=True,
                ).start()

    def _record_signal_meta(self, sig: SignalEvent) -> None:
        with self._lock:
            self._last_signal = {
                **sig.to_dict(),
                "detected_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            }

    def handle_physical_signal(self, sig: SignalEvent, *, now: float | None = None) -> str | None:
        """Ejecuta la acción dinámica configurada en settings para una señal física."""
        if not bool(self.settings.get("signals.enabled")):
            return None
        setting_key = f"signals.{sig.signal_code}_action"
        try:
            action = self.settings.get_str(setting_key)
        except KeyError:
            return None

        self._record_signal_meta(sig)
        self.perception.record_user_activity(now=now)
        ts = time.monotonic() if now is None else float(now)

        # Cualquier señal física válida confirma intención del usuario y sale de AWAITING_SIGNAL.
        if self._lifecycle_state == "awaiting_signal":
            self._lifecycle_state = "active"
            self._await_signal_until = 0.0

        LOGGER.info("Señal física detectada [%s] -> acción '%s'", sig.signal_code, action)

        if action == "none":
            self._emit_state(force=True)
            return action
        if action == "mode_play":
            self.set_mode("play", react_immediately=True)
            return action
        if action == "mode_focus":
            self.set_mode("focus", react_immediately=True)
            return action
        if action == "mode_companion":
            self.set_mode("companion", react_immediately=True)
            return action
        if action == "toggle_autonomy":
            self.set_enabled(not self.arbitrator.enabled)
            return action
        if action == "start_breathing":
            self.start_routine("breathing_446")
            return action
        if action == "high_five_ack":
            self.homeostasis.on_user_feedback("helped")
            self.perception.reset_desk_session(now=ts)
            self._emit_state(force=True)
            return action
        if action == "ack_or_companion":
            with self._lock:
                latest = self._latest_episode
            if latest is not None and latest.user_feedback is None and latest.episode_type in (
                "fatigue_nudge",
                "routine",
                "playful_spark",
            ):
                try:
                    self.record_feedback(latest.id, "helped")
                except Exception:
                    pass
                return action
            self.set_mode("companion", react_immediately=True)
            return action

        self._emit_state(force=True)
        return action

    def set_mode(
        self,
        mode: str,
        *,
        apply_ambient_light: bool = True,
        react_immediately: bool = True,
    ) -> dict[str, Any]:
        clean = self.arbitrator.set_mode(mode)
        self.settings.set("autonomy.mode", clean)
        now = time.monotonic()
        self._mode_entered_mono = now
        if self._lifecycle_state == "awaiting_signal":
            self._lifecycle_state = "active"
            self._await_signal_until = 0.0
        if clean != "manual_only":
            self.arbitrator.release_manual_override()
            self._courtesy_pause_until = 0.0
        self._persist_state()
        if apply_ambient_light and self.robot.connected and self._lifecycle_state != "charging":
            preset = MODE_AMBIENT_LIGHTS.get(clean, "idle_blue")
            try:
                self.robot.set_backpack_preset(preset)
                self._last_applied_ambient_mode = clean
            except Exception as exc:
                LOGGER.debug("No se pudo aplicar luz ambiental al cambiar modo: %s", exc)
        if (
            react_immediately
            and self.robot.connected
            and self._lifecycle_state != "charging"
            and clean != "manual_only"
        ):
            self._perform_mode_reaction(clean)
        snap = self.build_state_payload()
        self._emit_state(force=True)
        return snap

    def _perform_mode_reaction(self, mode: str) -> BehaviorEpisodeRecord | None:
        """Reacción física/expresiva inmediata al activar un modo operativo."""
        now = time.monotonic()
        if not self.arbitrator.can_run(ControlLevel.AUTONOMOUS, now=now):
            return None
        self._last_micro_life_mono = now
        if mode == "play":
            return self._execute_behavior(
                episode_type="mode_transition",
                behavior_code="mode_enter_play",
                trigger_reason="mode_switch_play",
                summary_key="autonomy.episode.mode_play",
                summary_params={},
                expression="amused",
                sfx="happy_chirp",
                backpack_preset="happy_green",
                head_angle_deg=26.0,
                lift_gesture=(58.0, 34.0),
                level=ControlLevel.AUTONOMOUS,
                now=now,
            )
        if mode == "focus":
            return self._execute_behavior(
                episode_type="mode_transition",
                behavior_code="mode_enter_focus",
                trigger_reason="mode_switch_focus",
                summary_key="autonomy.episode.mode_focus",
                summary_params={},
                expression="neutral",
                sfx=None,
                backpack_preset="focus_indigo",
                head_angle_deg=8.0,
                level=ControlLevel.AUTONOMOUS,
                now=now,
            )
        return self._execute_behavior(
            episode_type="mode_transition",
            behavior_code="mode_enter_companion",
            trigger_reason="mode_switch_companion",
            summary_key="autonomy.episode.mode_companion",
            summary_params={},
            expression="sarcastic",
            sfx="curious_beep",
            backpack_preset="idle_blue",
            head_angle_deg=18.0,
            level=ControlLevel.AUTONOMOUS,
            now=now,
        )

    def start_routine(
        self,
        routine_code: str,
        *,
        trigger_reason: str = "manual_routine",
        now: float | None = None,
    ) -> BehaviorEpisodeRecord | None:
        """Ejecuta una rutina guiada multi-actuador en nivel L2 (interrumpible <50 ms)."""
        code = str(routine_code).strip().lower()
        if code not in VALID_ROUTINES:
            raise ValueError(f"Rutina inválida: '{routine_code}'. Permitidas: {VALID_ROUTINES}")
        if not self.robot.connected:
            return None

        ts = time.monotonic() if now is None else float(now)
        if trigger_reason == "manual_routine":
            self.arbitrator.release_manual_override()
            if self._lifecycle_state == "awaiting_signal":
                self._lifecycle_state = "active"

        owner = f"L2:{code}"
        cancel_evt = self.arbitrator.begin_slot(ControlLevel.ACTIVE_ROUTINE, owner, now=ts)
        if cancel_evt is None:
            return None

        t0 = time.perf_counter()
        arb = self.arbitrator.snapshot(now=ts)
        perc = self.perception.snapshot(now=ts)
        homeo = self.homeostasis.snapshot()
        ep_id = self.episodes_repo.start_episode(
            episode_type="routine",
            behavior_code=code,
            layer="deterministic",
            mode=arb.mode,
            trigger_reason=trigger_reason,
            summary_key=f"autonomy.routine.{code}",
            summary_params={},
            context={"homeostasis": homeo.to_dict(), "perception": perc.to_dict(), "mode": arb.mode},
        )
        with self._lock:
            self._active_episode_id = ep_id
            self._active_routine = code
        self._emit_state(force=True)

        tel = self.robot.latest_telemetry
        allow_wiggle = bool(
            tel is not None
            and not tel.is_on_charger
            and self._surface_verified
            and (
                bool(self.settings.get("autonomy.allow_safe_movement"))
                or bool(self.settings.get("autonomy.explore_enabled"))
            )
        )

        outcome_str = "completed"
        implicit_reward: float | None = None
        routine_res: RoutineOutcome | None = None
        try:
            if code == "breathing_446":
                routine_res = run_breathing_446(robot=self.robot, cancel_evt=cancel_evt)
            elif code == "high_five_lift":
                routine_res = run_high_five_lift(
                    robot=self.robot,
                    lift_detector=self.lift_detector,
                    perception=self.perception,
                    cancel_evt=cancel_evt,
                    allow_wiggle=allow_wiggle,
                )
            elif code == "stretch_dance":
                routine_res = run_stretch_dance(
                    robot=self.robot,
                    cancel_evt=cancel_evt,
                    allow_wiggle=allow_wiggle,
                )
            else:
                routine_res = run_eye_rest_20s(robot=self.robot, cancel_evt=cancel_evt)

            if cancel_evt.is_set() or (routine_res is not None and not routine_res.completed):
                outcome_str = self.arbitrator.last_interrupt_reason or "interrupted_manual"
                implicit_reward = -0.25 if outcome_str == "interrupted_manual" else -0.5
            elif routine_res is not None and routine_res.user_engaged:
                implicit_reward = 0.8
        finally:
            self.arbitrator.end_slot(owner)
            duration_ms = int(round((time.perf_counter() - t0) * 1000.0))
            self.episodes_repo.finish_episode(
                ep_id,
                outcome=outcome_str,
                duration_ms=duration_ms,
                reward_score=implicit_reward,
            )
            self.autonomy_state_repo.increment_counters(episodes_delta=1)
            with self._lock:
                self._active_episode_id = None
                self._active_routine = None
                self._total_episodes += 1

        if outcome_str == "completed":
            self.homeostasis.on_episode_completed("fatigue_nudge")
            if routine_res is not None and routine_res.user_engaged:
                self.perception.reset_desk_session()
                self.homeostasis.on_user_feedback("helped")
                with self._lock:
                    self._helped_count += 1
                self.autonomy_state_repo.increment_counters(helped_delta=1)

        record = self.episodes_repo.get(ep_id)
        if record is not None:
            with self._lock:
                self._latest_episode = record
            self._emit_episode(record)
        self._emit_state(force=True)
        return record

    def set_enabled(self, enabled: bool) -> dict[str, Any]:
        flag = self.arbitrator.set_enabled(enabled)
        self.settings.set("autonomy.enabled", flag)
        self._persist_state()
        snap = self.build_state_payload()
        self._emit_state(force=True)
        return snap

    def release_manual_override(self) -> dict[str, Any]:
        self.arbitrator.release_manual_override()
        snap = self.build_state_payload()
        self._emit_state(force=True)
        return snap

    def record_feedback(self, episode_id: int, feedback: str) -> BehaviorEpisodeRecord:
        reward_map = {
            "helped": 1.0,
            "not_now": -0.5,
            "focus_now": 0.2,
        }
        if feedback not in reward_map:
            raise ValueError(f"Feedback inválido: '{feedback}'")

        updated = self.episodes_repo.set_feedback(
            episode_id,
            feedback=feedback,
            reward_score=reward_map[feedback],
        )
        if updated is None:
            raise KeyError(f"Episodio no encontrado: {episode_id}")

        self.perception.record_user_activity()
        self.homeostasis.on_user_feedback(feedback)

        with self._lock:
            if self._latest_episode is not None and self._latest_episode.id == updated.id:
                self._latest_episode = updated
            if feedback == "helped":
                self._helped_count += 1
                self.autonomy_state_repo.increment_counters(helped_delta=1)
                self.perception.reset_desk_session()
            elif feedback == "not_now":
                self._courtesy_pause_until = time.monotonic() + 180.0
            elif feedback == "focus_now":
                self.arbitrator.set_mode("focus")
                self.settings.set("autonomy.mode", "focus")
                self._mode_entered_mono = time.monotonic()
                if self.robot.connected:
                    try:
                        self.robot.set_backpack_preset("focus_indigo")
                    except Exception:
                        pass

        self._persist_state()
        self._emit_episode(updated)
        self._emit_state(force=True)
        return updated

    def trigger_manual_nudge(self) -> BehaviorEpisodeRecord | None:
        """Ejecuta una iniciativa de compañía bajo demanda (útil para pruebas en vivo)."""
        if not self.robot.connected:
            return None
        self.arbitrator.release_manual_override()
        now = time.monotonic()
        return self._execute_behavior(
            episode_type="fatigue_nudge",
            behavior_code="desk_fatigue_check",
            trigger_reason="manual_test_trigger",
            summary_key="autonomy.episode.desk_fatigue_check",
            summary_params={"minutes": round(self.perception.snapshot(now=now).desk_session_min, 1)},
            expression="amused",
            sfx="curious_beep",
            backpack_preset="calm_cyan",
            head_angle_deg=18.0,
            level=ControlLevel.AUTONOMOUS,
            now=now,
        )

    def serialize_episode(self, ep: BehaviorEpisodeRecord, locale: str | None = None) -> dict[str, Any]:
        active_locale = locale or self.settings.get_str("locale")
        try:
            summary = self.translator.t(ep.summary_key, locale=active_locale, **ep.summary_params)
        except Exception:
            summary = ep.summary_key
        return {
            "id": ep.id,
            "episode_type": ep.episode_type,
            "behavior_code": ep.behavior_code,
            "layer": ep.layer,
            "mode": ep.mode,
            "trigger_reason": ep.trigger_reason,
            "summary": summary,
            "outcome": ep.outcome,
            "user_feedback": ep.user_feedback,
            "reward_score": ep.reward_score,
            "duration_ms": ep.duration_ms,
            "started_at": ep.started_at,
            "ended_at": ep.ended_at,
        }

    def build_state_payload(self, locale: str | None = None, *, now: float | None = None) -> dict[str, Any]:
        ts = time.monotonic() if now is None else float(now)
        arb = self.arbitrator.snapshot(now=ts)
        perc = self.perception.snapshot(now=ts)
        homeo = self.homeostasis.snapshot()
        with self._lock:
            latest = self._latest_episode
            total_ep = self._total_episodes
            helped = self._helped_count
            lifecycle_state = self._lifecycle_state
            await_rem = max(0.0, self._await_signal_until - ts) if lifecycle_state == "awaiting_signal" else 0.0
            surface_verified = self._surface_verified
            last_signal = dict(self._last_signal) if self._last_signal else None
            active_routine = self._active_routine
        recent_records = self.episodes_repo.recent(limit=6)
        return {
            "arbitrator": arb.to_dict(),
            "lifecycle": {
                "state": lifecycle_state,
                "await_signal_remaining_s": round(await_rem, 1),
                "surface_verified": surface_verified,
                "active_routine": active_routine,
                "auto_connect_enabled": bool(self.settings.get("autonomy.auto_connect_enabled")),
                "manual_disconnect_hold": self._manual_disconnect_hold,
                "last_signal": last_signal,
            },
            "homeostasis": homeo.to_dict(),
            "perception": perc.to_dict(),
            "metrics": {
                "total_episodes": total_ep,
                "helped_count": helped,
                "telemetry_samples_count": self.telemetry_repo.count(),
            },
            "latest_episode": self.serialize_episode(latest, locale=locale) if latest else None,
            "recent_episodes": [self.serialize_episode(r, locale=locale) for r in recent_records],
        }

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            tick_s = max(0.25, min(5.0, self.settings.get_float("autonomy.tick_interval_s")))
            try:
                self.tick_once()
            except Exception as exc:
                LOGGER.warning("Error en tick del motor autónomo: %s", exc)
            self._stop_event.wait(timeout=tick_s)

    def _maybe_auto_connect(self, ts: float) -> bool:
        """AutoConnectSupervisor: conecta sin panel web cuando wlan0 enlaza con Cozmo."""
        if self.robot.connected:
            return True
        if not bool(self.settings.get("autonomy.auto_connect_enabled")):
            return False
        if self._wifi_monitor is None:
            return False
        # Solo auto-conecta en hardware real (o si se inyectó wifi_monitor explícitamente en pruebas).
        if not isinstance(self.robot.transport, PyCozmoTransport) and not getattr(
            self._wifi_monitor, "_allow_mock_autoconnect", False
        ):
            return False

        wifi = self._wifi_monitor.snapshot()
        if wifi.status == "disconnected":
            # Si Cozmo se durmió/apagó y luego despierta, libera la pausa manual de desconexión.
            self._manual_disconnect_hold = False
            self._auto_connect_backoff_s = max(
                2.0, self.settings.get_float("autonomy.auto_connect_retry_s")
            )
            return False

        if wifi.status != "ready" or self._manual_disconnect_hold:
            return False

        if (ts - self._last_auto_connect_attempt_mono) < self._auto_connect_backoff_s:
            return False

        self._last_auto_connect_attempt_mono = ts
        try:
            self.robot.connect(enable_camera=True, enable_watchdog=True)
            self._auto_connect_backoff_s = max(
                2.0, self.settings.get_float("autonomy.auto_connect_retry_s")
            )
            msg = self.translator.t("autonomy.log.auto_connected")
            self.logs.record(event_type="robot_connection", source="auto_connect", summary=msg)
            LOGGER.info(msg)
            if self._on_auto_connect_callback is not None:
                self._on_auto_connect_callback()
            return True
        except RobotConnectionError as exc:
            self._auto_connect_backoff_s = min(20.0, self._auto_connect_backoff_s * 1.6)
            LOGGER.debug("Auto-conexión pendiente (%s); reintento en %.1f s.", exc, self._auto_connect_backoff_s)
            return False

    def tick_once(self, *, now: float | None = None) -> BehaviorEpisodeRecord | None:
        """Ejecuta un paso determinista del motor autónomo (testeable sincrónicamente)."""
        ts = time.monotonic() if now is None else float(now)
        dt_s = max(0.0, ts - self._last_tick_mono)
        self._last_tick_mono = ts

        # Procesar ventana de multi-toques o pulsación larga del botón físico del lomo.
        if bool(self.settings.get("signals.enabled")):
            pending_btn = self.button_detector.poll(now=ts)
            if pending_btn is not None:
                self.handle_physical_signal(pending_btn, now=ts)

        # Auto-conexión headless cuando Cozmo está desconectado.
        if not self.robot.connected:
            self._lifecycle_state = "offline"
            self._surface_verified = False
            self._maybe_auto_connect(ts)
            if not self.robot.connected:
                if (ts - self._last_state_emit_mono) >= 3.0:
                    self._emit_state(now=ts)
                return None

        # Sincronizar bloqueo L0 con el estado real del guardián de seguridad.
        safety_latched = bool(
            self.robot.guardian.emergency_latched or self.robot.guardian.is_picked_up
        )
        self.arbitrator.set_safety_latched(safety_latched, reason="guardian_active")

        telemetry = self.robot.latest_telemetry
        battery_pct: int | None = None
        is_on_charger = False
        if telemetry is not None:
            is_on_charger = telemetry.is_on_charger
            try:
                battery_pct = self.robot.assess_current_battery().percent
            except Exception:
                battery_pct = None

        perc = self.perception.snapshot(now=ts)
        arb = self.arbitrator.snapshot(now=ts)
        fatigue_nudge_min = self.settings.get_float("autonomy.desk_fatigue_nudge_min")

        homeo = self.homeostasis.step(
            dt_s=dt_s,
            mode=arb.mode,
            battery_percent=battery_pct,
            is_on_charger=is_on_charger,
            presence_detected=perc.presence_detected,
            motion_score=perc.motion_score,
            desk_session_min=perc.desk_session_min,
            fatigue_nudge_min=fatigue_nudge_min,
        )

        # Muestreo periódico de telemetría solo cuando Cozmo está conectado y enviando datos reales.
        if self.robot.connected and telemetry is not None:
            sample_interval = max(
                2.0, self.settings.get_float("autonomy.telemetry_sample_interval_s")
            )
            if (ts - self._last_sample_mono) >= sample_interval:
                self._last_sample_mono = ts
                self._queue_telemetry_sample(telemetry, perc, arb, homeo)

        # Persistir estado homeostático cada 30 s para sobrevivir reinicios.
        if (ts - self._last_state_persist_mono) >= 30.0:
            self._last_state_persist_mono = ts
            self._persist_state()

        # Difundir estado autónomo por WebSocket.
        emit_interval = 1.0 if (
            arb.manual_lease_remaining_s > 0 or self._lifecycle_state == "awaiting_signal"
        ) else 2.5
        if (ts - self._last_state_emit_mono) >= emit_interval:
            self._emit_state(now=ts)

        if not self.arbitrator.can_run(ControlLevel.AUTONOMOUS, now=ts):
            return None

        # === MÁQUINA DE CICLO DE VIDA BASE <-> ESCRITORIO ===
        # Esperar al menos un paquete de telemetría real antes de decidir estado en base vs escritorio.
        if telemetry is None:
            return None

        if is_on_charger:
            return self._handle_charging_lifecycle(ts=ts, homeo=homeo)

        # Fuera de la base de carga: auto-verifica superficie IR contra perfil calibrado.
        tol = self.settings.get_float("autonomy.surface_auto_verify_tolerance")
        self._surface_verified = self.robot.guardian.matches_active_surface(
            telemetry.cliff_raw, tolerance=tol
        )

        # Transición desde base de carga o conexión directa en escritorio -> ventana AWAITING_SIGNAL.
        if self._lifecycle_state in ("charging", "offline"):
            await_s = max(0.0, self.settings.get_float("autonomy.await_signal_timeout_s"))
            trigger = "undocked_from_charger" if self._lifecycle_state == "charging" else "connected_on_desk"
            if await_s > 0.0 and bool(self.settings.get("autonomy.auto_transitions_enabled")):
                self._lifecycle_state = "awaiting_signal"
                self._await_signal_until = ts + await_s
                self._last_charging_light = None
                self._last_applied_ambient_mode = None
                return self._execute_behavior(
                    episode_type="lifecycle",
                    behavior_code="await_signal_prompt",
                    trigger_reason=trigger,
                    summary_key="autonomy.episode.awaiting_signal",
                    summary_params={"seconds": int(round(await_s))},
                    expression="listening_sign",
                    sfx="curious_beep",
                    backpack_preset="calm_cyan",
                    head_angle_deg=24.0,
                    level=ControlLevel.AUTONOMOUS,
                    now=ts,
                )
            self._lifecycle_state = "active"
            self._mode_entered_mono = ts

        if self._lifecycle_state == "awaiting_signal":
            if ts >= self._await_signal_until:
                self._lifecycle_state = "active"
                self._await_signal_until = 0.0
                self._mode_entered_mono = ts
                # Si no se indicó ninguna señal física, pasa automáticamente a Compañía.
                if arb.mode != "companion":
                    self.arbitrator.set_mode("companion")
                    self.settings.set("autonomy.mode", "companion")
                self._last_applied_ambient_mode = "companion"
                return self._execute_behavior(
                    episode_type="lifecycle",
                    behavior_code="auto_enter_companion",
                    trigger_reason="await_signal_timeout",
                    summary_key="autonomy.episode.auto_companion",
                    summary_params={},
                    expression="amused",
                    sfx="happy_chirp",
                    backpack_preset="idle_blue",
                    head_angle_deg=18.0,
                    level=ControlLevel.AUTONOMOUS,
                    now=ts,
                )
            return None

        # === TRANSICIONES AUTÓNOMAS ENTRE MODOS ===
        if bool(self.settings.get("autonomy.auto_transitions_enabled")):
            transitioned = self._evaluate_mode_transitions(
                ts=ts,
                mode=arb.mode,
                perc=perc,
                homeo=homeo,
                fatigue_nudge_min=fatigue_nudge_min,
            )
            if transitioned is not None:
                return transitioned

        # Sincronizar luz ambiental del modo si cambió.
        current_mode = self.arbitrator.mode
        if self._last_applied_ambient_mode != current_mode:
            preset = MODE_AMBIENT_LIGHTS.get(current_mode, "idle_blue")
            try:
                self.robot.set_backpack_preset(preset)
                self._last_applied_ambient_mode = current_mode
            except Exception:
                pass

        return self._evaluate_deterministic_rules(
            ts=ts,
            mode=current_mode,
            is_on_charger=is_on_charger,
            perc=perc,
            homeo=homeo,
            fatigue_nudge_min=fatigue_nudge_min,
        )

    def _handle_charging_lifecycle(self, *, ts: float, homeo: Any) -> BehaviorEpisodeRecord | None:
        """Comportamiento tranquilo y silencioso mientras Cozmo carga sobre su base."""
        target_light = "happy_green" if homeo.energy >= 0.85 else "battery_amber"
        entering = self._lifecycle_state != "charging"
        self._lifecycle_state = "charging"
        self._surface_verified = False
        self._last_applied_ambient_mode = None

        if entering:
            self._last_charging_blink_mono = ts
            self._last_charging_light = target_light
            return self._execute_behavior(
                episode_type="lifecycle",
                behavior_code="docked_charging",
                trigger_reason="placed_on_charger",
                summary_key="autonomy.episode.docked_charging",
                summary_params={},
                expression="sleepy",
                sfx=None,
                backpack_preset=target_light,
                head_angle_deg=-10.0,
                level=ControlLevel.AUTONOMOUS,
                now=ts,
            )

        if self._last_charging_light != target_light:
            try:
                self.robot.set_backpack_preset(target_light)
                self._last_charging_light = target_light
            except Exception:
                pass

        if (ts - self._last_charging_blink_mono) >= 45.0:
            self._last_charging_blink_mono = ts
            try:
                self.robot.blink()
            except Exception:
                pass
        return None

    def _evaluate_mode_transitions(
        self,
        *,
        ts: float,
        mode: str,
        perc: Any,
        homeo: Any,
        fatigue_nudge_min: float,
    ) -> BehaviorEpisodeRecord | None:
        """Transiciones automáticas entre COMPANION, PLAY y FOCUS sin abrir el panel web."""
        in_courtesy_pause = ts < self._courtesy_pause_until
        mode_elapsed_min = max(0.0, (ts - self._mode_entered_mono) / 60.0)
        initiative_cd = max(20.0, self.settings.get_float("autonomy.initiative_cooldown_s"))

        # 1. COMPANION -> PLAY: si llevas mucho rato seguido en el PC, te activa para que te muevas.
        if (
            mode == "companion"
            and not in_courtesy_pause
            and perc.presence_detected
            and perc.desk_session_min >= fatigue_nudge_min
            and (ts - self._last_initiative_mono) >= initiative_cd
        ):
            self._last_initiative_mono = ts
            self._mode_entered_mono = ts
            self.arbitrator.set_mode("play")
            self.settings.set("autonomy.mode", "play")
            self._last_applied_ambient_mode = "play"
            return self.start_routine("stretch_dance", trigger_reason="desk_fatigue_auto_play", now=ts)

        # 2. FOCUS -> PLAY: al completar un bloque de concentración, invita a pausa activa.
        focus_block_min = max(5.0, self.settings.get_float("autonomy.focus_block_min"))
        if mode == "focus" and mode_elapsed_min >= focus_block_min:
            self._mode_entered_mono = ts
            self._last_initiative_mono = ts
            self.arbitrator.set_mode("play")
            self.settings.set("autonomy.mode", "play")
            self._last_applied_ambient_mode = "play"
            return self.start_routine("eye_rest_20s", trigger_reason="focus_block_completed", now=ts)

        # 3. PLAY -> COMPANION: tras la ventana de juego sin interacción, regresa suave a Compañía.
        play_max_min = max(1.0, self.settings.get_float("autonomy.play_max_min"))
        if mode == "play" and mode_elapsed_min >= play_max_min:
            self._mode_entered_mono = ts
            self.arbitrator.set_mode("companion")
            self.settings.set("autonomy.mode", "companion")
            self._last_applied_ambient_mode = "companion"
            return self._execute_behavior(
                episode_type="mode_transition",
                behavior_code="auto_return_companion",
                trigger_reason="play_session_completed",
                summary_key="autonomy.episode.mode_companion",
                summary_params={},
                expression="neutral",
                sfx=None,
                backpack_preset="idle_blue",
                head_angle_deg=16.0,
                level=ControlLevel.AUTONOMOUS,
                now=ts,
            )

        return None

    def _evaluate_deterministic_rules(
        self,
        *,
        ts: float,
        mode: str,
        is_on_charger: bool,
        perc: Any,
        homeo: Any,
        fatigue_nudge_min: float,
    ) -> BehaviorEpisodeRecord | None:
        # 1. Alerta dramática de batería baja (detiene exploración y pide volver a su base).
        if homeo.energy < 0.22 and not is_on_charger and (ts - self._last_battery_drama_mono) >= 180.0:
            self._last_battery_drama_mono = ts
            return self._execute_behavior(
                episode_type="low_battery_drama",
                behavior_code="dramatic_battery_warning",
                trigger_reason="low_battery",
                summary_key="autonomy.episode.low_battery",
                summary_params={"percent": int(round(homeo.energy * 100))},
                expression="dramatic_battery",
                sfx="ironic_sigh",
                backpack_preset="battery_amber",
                head_angle_deg=-8.0,
                level=ControlLevel.AUTONOMOUS,
                now=ts,
            )

        micro_interval = max(5.0, self.settings.get_float("autonomy.micro_life_min_interval_s"))
        initiative_cd = max(20.0, self.settings.get_float("autonomy.initiative_cooldown_s"))

        # 2. Modo Foco (Deep Work): silencio absoluto de iniciativas y orugas; solo parpadeo sutil.
        if mode == "focus":
            if (ts - self._last_micro_life_mono) >= (micro_interval * 1.6):
                self._last_micro_life_mono = ts
                return self._execute_behavior(
                    episode_type="focus_companion",
                    behavior_code="quiet_focus_blink",
                    trigger_reason="focus_ambient",
                    summary_key="autonomy.episode.focus_blink",
                    summary_params={},
                    expression=None,
                    do_blink=True,
                    sfx=None,
                    backpack_preset="focus_indigo",
                    head_angle_deg=None,
                    level=ControlLevel.AUTONOMOUS,
                    now=ts,
                )
            return None

        in_courtesy_pause = ts < self._courtesy_pause_until

        # 3. Saludo al regresar al escritorio tras ausencia prolongada.
        if not in_courtesy_pause and self.perception.consume_just_arrived():
            if (ts - self._last_initiative_mono) >= 30.0:
                self._last_initiative_mono = ts
                self._last_micro_life_mono = ts
                return self._execute_behavior(
                    episode_type="greeting",
                    behavior_code="welcome_back_ironic",
                    trigger_reason="presence_arrived",
                    summary_key="autonomy.episode.welcome_back",
                    summary_params={},
                    expression="amused",
                    sfx="happy_chirp",
                    backpack_preset="happy_green" if mode == "play" else "idle_blue",
                    head_angle_deg=18.0,
                    lift_gesture=(56.0, 34.0),
                    level=ControlLevel.AUTONOMOUS,
                    now=ts,
                )

        # 4. Recordatorio de fatiga cuando auto_transitions está desactivado.
        if (
            not bool(self.settings.get("autonomy.auto_transitions_enabled"))
            and not in_courtesy_pause
            and perc.presence_detected
            and perc.desk_session_min >= fatigue_nudge_min
            and (ts - self._last_initiative_mono) >= initiative_cd
        ):
            self._last_initiative_mono = ts
            self._last_micro_life_mono = ts
            return self._execute_behavior(
                episode_type="fatigue_nudge",
                behavior_code="desk_fatigue_check",
                trigger_reason="desk_fatigue_threshold",
                summary_key="autonomy.episode.desk_fatigue_check",
                summary_params={"minutes": int(round(perc.desk_session_min))},
                expression="side_eye",
                sfx="curious_beep",
                backpack_preset="calm_cyan",
                head_angle_deg=22.0,
                level=ControlLevel.AUTONOMOUS,
                now=ts,
            )

        # 5. Repertorio rico por modo (PLAY vs COMPANION).
        effective_micro_interval = micro_interval * (0.75 if mode == "play" else 1.0)
        if (ts - self._last_micro_life_mono) < effective_micro_interval:
            return None
        self._last_micro_life_mono = ts

        # 5A. Modo PLAY: alterna rutinas activas multi-actuador con gestos juguetones.
        if mode == "play":
            self._play_cycle_index = (self._play_cycle_index + 1) % 4
            if self._play_cycle_index == 1 and not in_courtesy_pause:
                return self.start_routine("high_five_lift", trigger_reason="play_mode_cycle", now=ts)
            if self._play_cycle_index == 3 and not in_courtesy_pause:
                return self.start_routine("stretch_dance", trigger_reason="play_mode_cycle", now=ts)
            return self._execute_behavior(
                episode_type="playful_spark",
                behavior_code="playful_lift_wave",
                trigger_reason="play_mode_spark",
                summary_key="autonomy.episode.playful_wave",
                summary_params={},
                expression="amused" if self._play_cycle_index == 0 else "sarcastic",
                sfx="happy_chirp" if not in_courtesy_pause else None,
                backpack_preset="happy_green",
                head_angle_deg=26.0 if self._play_cycle_index == 0 else 12.0,
                lift_gesture=(64.0, 34.0),
                level=ControlLevel.AUTONOMOUS,
                now=ts,
            )

        # 5B. Modo COMPANION: combina exploración prudente, curiosidad, ironía y micro-vida.
        self._micro_life_index = (self._micro_life_index + 1) % 6

        if self._micro_life_index == 0:
            return self._execute_behavior(
                episode_type="micro_life",
                behavior_code="organic_blink",
                trigger_reason="micro_life_cadence",
                summary_key="autonomy.episode.organic_blink",
                summary_params={},
                expression=None,
                do_blink=True,
                sfx=None,
                backpack_preset=None,
                head_angle_deg=None,
                level=ControlLevel.AUTONOMOUS,
                now=ts,
            )

        # Paso de exploración segura del entorno (descubre espacio libre y obstáculos en mapa 2D).
        can_explore = (
            bool(self.settings.get("autonomy.explore_enabled"))
            and not is_on_charger
            and self._surface_verified
            and homeo.energy >= 0.25
        )
        if self._micro_life_index in (1, 4) and can_explore:
            return self._execute_explore_step(ts=ts)

        if self._micro_life_index == 2 and perc.motion_zone != "none":
            allow_move = bool(self.settings.get("autonomy.allow_safe_movement")) or can_explore
            turn_dir = (
                perc.motion_zone
                if (allow_move and not is_on_charger and self._surface_verified and perc.motion_zone in ("left", "right"))
                else None
            )
            angle = 28.0 if perc.motion_zone == "center" else 20.0
            return self._execute_behavior(
                episode_type="micro_life",
                behavior_code="curious_head_peek",
                trigger_reason=f"motion_{perc.motion_zone}",
                summary_key="autonomy.episode.curious_peek",
                summary_params={"zone": perc.motion_zone},
                expression="thinking",
                sfx="curious_beep" if not in_courtesy_pause else None,
                backpack_preset=None,
                head_angle_deg=angle,
                safe_turn_dir=turn_dir,
                level=ControlLevel.AUTONOMOUS,
                now=ts,
            )

        # Aburrimiento muy alto con presencia -> invitación interactiva 'Choca esos cinco'.
        if (
            self._micro_life_index == 3
            and homeo.boredom >= 0.72
            and perc.presence_detected
            and not in_courtesy_pause
            and (ts - self._last_initiative_mono) >= initiative_cd
        ):
            self._last_initiative_mono = ts
            return self.start_routine("high_five_lift", trigger_reason="boredom_play_invite", now=ts)

        if self._micro_life_index == 3 and homeo.boredom >= 0.40:
            return self._execute_behavior(
                episode_type="boredom_vent",
                behavior_code="ironic_yawn",
                trigger_reason="high_boredom",
                summary_key="autonomy.episode.ironic_bored",
                summary_params={},
                expression="unimpressed",
                sfx="ironic_sigh" if not in_courtesy_pause else None,
                backpack_preset="ironic_purple",
                head_angle_deg=-4.0,
                lift_gesture=(46.0, 34.0),
                level=ControlLevel.AUTONOMOUS,
                now=ts,
            )

        if self._micro_life_index == 5 and homeo.curiosity >= 0.58:
            return self._execute_behavior(
                episode_type="playful_spark",
                behavior_code="playful_lift_wave",
                trigger_reason="playful_curiosity",
                summary_key="autonomy.episode.playful_wave",
                summary_params={},
                expression="sarcastic",
                sfx=None,
                backpack_preset=None,
                head_angle_deg=24.0,
                lift_gesture=(62.0, 34.0),
                level=ControlLevel.AUTONOMOUS,
                now=ts,
            )

        poses = (
            (26.0, "sarcastic"),
            (4.0, "side_eye"),
            (32.0, "amused"),
            (14.0, "suspicious"),
        )
        head_deg, expr_name = poses[self._scan_pose_index % len(poses)]
        self._scan_pose_index += 1
        return self._execute_behavior(
            episode_type="micro_life",
            behavior_code="ambient_glance",
            trigger_reason="micro_life_cadence",
            summary_key="autonomy.episode.ambient_glance",
            summary_params={},
            expression=expr_name,
            sfx=None,
            backpack_preset=None,
            head_angle_deg=head_deg,
            level=ControlLevel.AUTONOMOUS,
            now=ts,
        )

    def _execute_explore_step(self, *, ts: float) -> BehaviorEpisodeRecord | None:
        owner = "L3:desk_explore"
        cancel_evt = self.arbitrator.begin_slot(ControlLevel.AUTONOMOUS, owner, now=ts)
        if cancel_evt is None:
            return None

        t0 = time.perf_counter()
        arb = self.arbitrator.snapshot(now=ts)
        perc = self.perception.snapshot(now=ts)
        homeo = self.homeostasis.snapshot()
        ep_id = self.episodes_repo.start_episode(
            episode_type="exploration",
            behavior_code="desk_explore_step",
            layer="deterministic",
            mode=arb.mode,
            trigger_reason="companion_explorer",
            summary_key="autonomy.episode.explore_step",
            summary_params={},
            context={"homeostasis": homeo.to_dict(), "perception": perc.to_dict(), "mode": arb.mode},
        )
        with self._lock:
            self._active_episode_id = ep_id

        outcome = "completed"
        implicit_reward: float | None = None
        try:
            try:
                self.robot.show_expression("thinking", transition_steps=1)
            except Exception:
                pass
            res = self.explorer.execute_step(
                max_radius_mm=self.settings.get_float("autonomy.explore_max_radius_mm"),
                step_speed_mmps=self.settings.get_float("autonomy.explore_step_speed_mmps"),
                step_duration_s=self.settings.get_float("autonomy.explore_step_duration_s"),
                cancel_evt=cancel_evt,
            )
            if cancel_evt.is_set():
                outcome = self.arbitrator.last_interrupt_reason or "interrupted_manual"
                implicit_reward = -0.25 if outcome == "interrupted_manual" else -0.5
            elif res.obstacle_detected:
                LOGGER.info("Explorador detectó obstáculo en escritorio: %s", res.detail)
        finally:
            self.arbitrator.end_slot(owner)
            duration_ms = int(round((time.perf_counter() - t0) * 1000.0))
            self.episodes_repo.finish_episode(
                ep_id,
                outcome=outcome,
                duration_ms=duration_ms,
                reward_score=implicit_reward,
            )
            self.autonomy_state_repo.increment_counters(episodes_delta=1)
            with self._lock:
                self._active_episode_id = None
                self._total_episodes += 1

        record = self.episodes_repo.get(ep_id)
        if record is not None:
            with self._lock:
                self._latest_episode = record
            self._emit_episode(record)
        self._emit_state(force=True)
        return record

    def _execute_behavior(
        self,
        *,
        episode_type: str,
        behavior_code: str,
        trigger_reason: str,
        summary_key: str,
        summary_params: dict[str, Any],
        expression: str | None,
        sfx: str | None,
        backpack_preset: str | None,
        head_angle_deg: float | None,
        level: ControlLevel,
        now: float,
        do_blink: bool = False,
        lift_gesture: tuple[float, float] | None = None,
        safe_turn_dir: str | None = None,
    ) -> BehaviorEpisodeRecord | None:
        owner = f"{level.code}:{behavior_code}"
        cancel_evt = self.arbitrator.begin_slot(level, owner, now=now)
        if cancel_evt is None:
            return None

        t0 = time.perf_counter()
        arb = self.arbitrator.snapshot(now=now)
        perc = self.perception.snapshot(now=now)
        homeo = self.homeostasis.snapshot()
        context = {
            "homeostasis": homeo.to_dict(),
            "perception": perc.to_dict(),
            "mode": arb.mode,
        }

        ep_id = self.episodes_repo.start_episode(
            episode_type=episode_type,
            behavior_code=behavior_code,
            layer="deterministic",
            mode=arb.mode,
            trigger_reason=trigger_reason,
            summary_key=summary_key,
            summary_params=summary_params,
            context=context,
        )
        with self._lock:
            self._active_episode_id = ep_id

        outcome = "completed"
        implicit_reward: float | None = None
        try:
            if cancel_evt.is_set():
                outcome = self.arbitrator.last_interrupt_reason or "interrupted_manual"
            else:
                if backpack_preset is not None and not cancel_evt.is_set():
                    try:
                        self.robot.set_backpack_preset(backpack_preset)
                    except Exception:
                        pass

                if expression is not None and not cancel_evt.is_set():
                    try:
                        self.robot.show_expression(expression, transition_steps=1)
                    except Exception:
                        pass

                if do_blink and not cancel_evt.is_set():
                    try:
                        self.robot.blink()
                    except Exception:
                        pass

                if head_angle_deg is not None and not cancel_evt.is_set():
                    try:
                        self.robot.set_head_angle_deg(head_angle_deg)
                    except Exception:
                        pass

                if lift_gesture is not None and not cancel_evt.is_set():
                    up_mm, down_mm = lift_gesture
                    try:
                        self.robot.set_lift_height_mm(up_mm)
                        if not cancel_evt.wait(timeout=0.35):
                            self.robot.set_lift_height_mm(down_mm)
                    except Exception:
                        pass

                if safe_turn_dir in ("left", "right") and not cancel_evt.is_set():
                    tel = self.robot.latest_telemetry
                    profile = self.robot.guardian.active_profile
                    if (
                        tel is not None
                        and not tel.is_on_charger
                        and profile is not None
                        and profile.min_contrast_ok
                    ):
                        turn_speed = 38.0
                        l_spd = -turn_speed if safe_turn_dir == "left" else turn_speed
                        r_spd = turn_speed if safe_turn_dir == "left" else -turn_speed
                        try:
                            self.robot.safe_drive(l_spd, r_spd, duration_s=0.24)
                        except Exception:
                            pass

                if sfx is not None and not cancel_evt.is_set():
                    try:
                        self.robot.play_sfx(sfx, force=False)
                    except Exception:
                        pass

                if cancel_evt.is_set():
                    outcome = self.arbitrator.last_interrupt_reason or "interrupted_manual"
        finally:
            self.arbitrator.end_slot(owner)
            duration_ms = int(round((time.perf_counter() - t0) * 1000.0))
            if outcome == "interrupted_manual":
                implicit_reward = -0.25
            elif outcome == "interrupted_safety":
                implicit_reward = -0.5

            self.episodes_repo.finish_episode(
                ep_id,
                outcome=outcome,
                duration_ms=duration_ms,
                reward_score=implicit_reward,
            )
            self.autonomy_state_repo.increment_counters(episodes_delta=1)
            with self._lock:
                self._active_episode_id = None
                self._total_episodes += 1

        if outcome == "completed":
            self.homeostasis.on_episode_completed(episode_type)

        record = self.episodes_repo.get(ep_id)
        if record is not None:
            with self._lock:
                self._latest_episode = record
            self._emit_episode(record)
        self._emit_state(force=True)
        return record

    def _queue_telemetry_sample(
        self,
        telemetry: RobotTelemetry,
        perc: Any,
        arb: Any,
        homeo: Any,
    ) -> None:
        sample = {
            "sampled_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            "battery_volts": round(float(telemetry.battery_voltage), 3),
            "cliff_ir": round(float(telemetry.cliff_raw), 2),
            "head_angle_deg": round(float(telemetry.head_angle_deg), 1),
            "lift_height_mm": round(float(telemetry.lift_height_mm), 1),
            "is_on_charger": 1 if telemetry.is_on_charger else 0,
            "is_picked_up": 1 if self.robot.guardian.is_picked_up else 0,
            "motion_score": round(float(perc.motion_score), 2),
            "presence_detected": 1 if perc.presence_detected else 0,
            "brightness": round(float(perc.brightness), 1),
            "active_mode": arb.mode,
            "control_level": arb.level_code,
            "energy": round(float(homeo.energy), 3),
            "curiosity": round(float(homeo.curiosity), 3),
            "boredom": round(float(homeo.boredom), 3),
            "affinity": round(float(homeo.affinity), 3),
            "desk_fatigue_min": round(float(homeo.desk_fatigue_min), 1),
        }
        flush_now = False
        with self._lock:
            self._pending_samples.append(sample)
            if len(self._pending_samples) >= 3:
                flush_now = True
        if flush_now:
            self.flush_telemetry_samples()

    def flush_telemetry_samples(self) -> int:
        with self._lock:
            if not self._pending_samples:
                return 0
            batch = list(self._pending_samples)
            self._pending_samples.clear()
        max_rows = max(100, self.settings.get_int("autonomy.telemetry_max_rows"))
        return self.telemetry_repo.record_batch(batch, max_rows=max_rows)

    def _persist_state(self) -> None:
        arb = self.arbitrator.snapshot()
        homeo = self.homeostasis.snapshot()
        self.autonomy_state_repo.save(
            enabled=arb.enabled,
            mode=arb.mode,
            energy=homeo.energy,
            curiosity=homeo.curiosity,
            boredom=homeo.boredom,
            affinity=homeo.affinity,
            desk_fatigue_min=homeo.desk_fatigue_min,
        )
        try:
            current_rs = self.robot_state_repo.get()
            self.robot_state_repo.update(
                mood=homeo.mood,
                sarcasm_level=current_rs.sarcasm_level,
                energy_level=homeo.energy,
                boredom_level=homeo.boredom,
                last_person_id=current_rs.last_person_id,
            )
        except Exception as exc:
            LOGGER.debug("No se pudo sincronizar robot_state: %s", exc)

    def _emit_state(self, *, force: bool = False, now: float | None = None) -> None:
        cb = self._on_state_callback
        if cb is None:
            return
        ts = time.monotonic() if now is None else float(now)
        if not force and (ts - self._last_state_emit_mono) < 0.8:
            return
        self._last_state_emit_mono = ts
        try:
            cb(self.build_state_payload(now=ts))
        except Exception as exc:
            LOGGER.debug("Error emitiendo estado autónomo: %s", exc)

    def _emit_episode(self, record: BehaviorEpisodeRecord) -> None:
        cb = self._on_episode_callback
        if cb is None:
            return
        try:
            cb(self.serialize_episode(record))
        except Exception as exc:
            LOGGER.debug("Error emitiendo episodio autónomo: %s", exc)
