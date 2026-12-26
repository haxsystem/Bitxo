"""Motor autónomo determinista (Sub-etapa 3A) con telemetría y episodios en SQLite."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from bitxo.autonomy.arbitrator import ControlArbitrator, ControlLevel, VALID_AUTONOMY_MODES
from bitxo.autonomy.homeostasis import HomeostaticEngine
from bitxo.autonomy.perception import PresenceMotionDetector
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
from bitxo.robot import BitxoRobotClient, CameraFramePacket, RobotTelemetry

LOGGER = logging.getLogger(__name__)

# Mapeo de luz ambiental por modo operativo (claves existentes en BACKPACK_LIGHT_PRESETS).
MODE_AMBIENT_LIGHTS: dict[str, str] = {
    "companion": "idle_blue",
    "focus": "focus_indigo",
    "play": "happy_green",
    "manual_only": "idle_blue",
}


class AutonomyEngine:
    """Orquesta micro-vida orgánica, percepción local, arbitraje L0-L3 y persistencia en BD."""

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
    ) -> None:
        self.robot = robot
        self.settings = settings
        self.autonomy_state_repo = autonomy_state_repo
        self.telemetry_repo = telemetry_repo
        self.episodes_repo = episodes_repo
        self.robot_state_repo = robot_state_repo
        self.logs = logs
        self.translator = translator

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

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._on_state_callback: Callable[[dict[str, Any]], None] | None = None
        self._on_episode_callback: Callable[[dict[str, Any]], None] | None = None

        self._last_tick_mono = time.monotonic()
        self._last_micro_life_mono = 0.0
        self._last_initiative_mono = 0.0
        self._last_battery_drama_mono = 0.0
        self._last_sample_mono = 0.0
        self._last_state_persist_mono = 0.0
        self._last_state_emit_mono = 0.0
        self._courtesy_pause_until = 0.0
        self._micro_life_index = 0
        self._scan_pose_index = 0
        self._pending_samples: list[dict[str, Any]] = []
        self._last_applied_ambient_mode: str | None = None
        self._active_episode_id: int | None = None
        self._latest_episode: BehaviorEpisodeRecord | None = None
        self._total_episodes = persisted.total_episodes
        self._helped_count = persisted.helped_count

        recent = self.episodes_repo.recent(limit=1)
        if recent:
            self._latest_episode = recent[0]

    def set_callbacks(
        self,
        *,
        on_state: Callable[[dict[str, Any]], None] | None = None,
        on_episode: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._on_state_callback = on_state
        self._on_episode_callback = on_episode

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

    def on_camera_frame(self, packet: CameraFramePacket) -> None:
        """Alimenta el detector local descartando ego-movimiento de orugas, cabeza y brazo."""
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

    def set_mode(
        self,
        mode: str,
        *,
        apply_ambient_light: bool = True,
        react_immediately: bool = True,
    ) -> dict[str, Any]:
        clean = self.arbitrator.set_mode(mode)
        self.settings.set("autonomy.mode", clean)
        if clean != "manual_only":
            # El usuario eligió un modo autónomo explícitamente: libera bloqueos previos.
            self.arbitrator.release_manual_override()
            self._courtesy_pause_until = 0.0
        self._persist_state()
        if apply_ambient_light and self.robot.connected:
            preset = MODE_AMBIENT_LIGHTS.get(clean, "idle_blue")
            try:
                self.robot.set_backpack_preset(preset)
                self._last_applied_ambient_mode = clean
            except Exception as exc:
                LOGGER.debug("No se pudo aplicar luz ambiental al cambiar modo: %s", exc)
        if react_immediately and self.robot.connected and clean != "manual_only":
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
        recent_records = self.episodes_repo.recent(limit=6)
        return {
            "arbitrator": arb.to_dict(),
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

    def tick_once(self, *, now: float | None = None) -> BehaviorEpisodeRecord | None:
        """Ejecuta un paso determinista del motor autónomo (testeable sincrónicamente)."""
        ts = time.monotonic() if now is None else float(now)
        dt_s = max(0.0, ts - self._last_tick_mono)
        self._last_tick_mono = ts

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

        # Difundir estado autónomo por WebSocket cada 2 s o cuando haya lease activo.
        emit_interval = 1.0 if arb.manual_lease_remaining_s > 0 else 2.5
        if (ts - self._last_state_emit_mono) >= emit_interval:
            self._emit_state(now=ts)

        # Decisión autónoma solo cuando Cozmo está conectado y L3 está permitido.
        if not self.robot.connected:
            return None
        if not self.arbitrator.can_run(ControlLevel.AUTONOMOUS, now=ts):
            return None

        # Sincronizar luz ambiental del modo si cambió.
        if self._last_applied_ambient_mode != arb.mode:
            preset = MODE_AMBIENT_LIGHTS.get(arb.mode, "idle_blue")
            try:
                self.robot.set_backpack_preset(preset)
                self._last_applied_ambient_mode = arb.mode
            except Exception:
                pass

        return self._evaluate_deterministic_rules(
            ts=ts,
            mode=arb.mode,
            is_on_charger=is_on_charger,
            perc=perc,
            homeo=homeo,
            fatigue_nudge_min=fatigue_nudge_min,
        )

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
        # 1. Alerta dramática de batería baja (solo fuera del cargador, cooldown 3 min).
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

        # 2. Modo Foco (Deep Work): silencio absoluto de iniciativas; solo parpadeo orgánico sutil.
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

        # Respetar pausa de cortesía tras "Ahora no".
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
                    level=ControlLevel.AUTONOMOUS,
                    now=ts,
                )

        # 4. Recordatorio anti-ansiedad tras sesión continua de escritorio.
        if (
            not in_courtesy_pause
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

        # 5. Micro-vida orgánica determinista con variedad real (cabeza, brazo, OLED y micro-giro seguro).
        effective_micro_interval = micro_interval * (0.7 if mode == "play" else 1.0)
        if (ts - self._last_micro_life_mono) >= effective_micro_interval:
            self._last_micro_life_mono = ts
            self._micro_life_index = (self._micro_life_index + 1) % 5

            # 5a. Parpadeo orgánico conservando la expresión actual.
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

            # 5b. Reacción curiosa a movimiento real (con micro-giro seguro opcional hacia la zona).
            if self._micro_life_index == 1 and perc.motion_zone != "none":
                allow_move = bool(self.settings.get("autonomy.allow_safe_movement"))
                turn_dir = (
                    perc.motion_zone
                    if (allow_move and not is_on_charger and perc.motion_zone in ("left", "right"))
                    else None
                )
                angle = 28.0 if perc.motion_zone == "center" else 20.0
                return self._execute_behavior(
                    episode_type="micro_life",
                    behavior_code="curious_head_peek",
                    trigger_reason=f"motion_{perc.motion_zone}",
                    summary_key="autonomy.episode.curious_peek",
                    summary_params={"zone": perc.motion_zone},
                    expression="amused" if mode == "play" else "thinking",
                    sfx="curious_beep" if (mode == "play" and not in_courtesy_pause) else None,
                    backpack_preset=None,
                    head_angle_deg=angle,
                    safe_turn_dir=turn_dir,
                    level=ControlLevel.AUTONOMOUS,
                    now=ts,
                )

            # 5c. Desahogo irónico por aburrimiento (cabeza baja + encogimiento de brazo + suspiro).
            if self._micro_life_index == 2 and homeo.boredom >= 0.40:
                return self._execute_behavior(
                    episode_type="boredom_vent",
                    behavior_code="ironic_yawn",
                    trigger_reason="high_boredom",
                    summary_key="autonomy.episode.ironic_bored",
                    summary_params={},
                    expression="unimpressed" if mode == "companion" else "sarcastic",
                    sfx="ironic_sigh" if not in_courtesy_pause else None,
                    backpack_preset="ironic_purple",
                    head_angle_deg=-4.0,
                    lift_gesture=(46.0, 34.0),
                    level=ControlLevel.AUTONOMOUS,
                    now=ts,
                )

            # 5d. Saludo juguetón con el brazo en modo juego o alta curiosidad (seguro incluso en base).
            if self._micro_life_index == 3 and (mode == "play" or homeo.curiosity >= 0.58):
                return self._execute_behavior(
                    episode_type="playful_spark",
                    behavior_code="playful_lift_wave",
                    trigger_reason="playful_curiosity",
                    summary_key="autonomy.episode.playful_wave",
                    summary_params={},
                    expression="amused" if mode == "play" else "sarcastic",
                    sfx="happy_chirp" if (mode == "play" and not in_courtesy_pause) else None,
                    backpack_preset="happy_green" if mode == "play" else None,
                    head_angle_deg=24.0,
                    lift_gesture=(62.0, 34.0),
                    level=ControlLevel.AUTONOMOUS,
                    now=ts,
                )

            # 5e. Exploración visual expresiva: nunca repite el mismo ángulo ni la misma cara.
            poses = (
                (26.0, "sarcastic"),
                (4.0, "side_eye"),
                (32.0, "amused"),
                (14.0, "suspicious"),
            )
            head_deg, expr_name = poses[self._scan_pose_index % len(poses)]
            self._scan_pose_index += 1
            if is_on_charger:
                head_deg = min(head_deg, 24.0)
            return self._execute_behavior(
                episode_type="micro_life",
                behavior_code="ambient_glance",
                trigger_reason="micro_life_cadence",
                summary_key="autonomy.episode.ambient_glance",
                summary_params={},
                expression=expr_name,
                sfx="curious_beep" if (mode == "play" and not in_courtesy_pause and self._scan_pose_index % 2 == 0) else None,
                backpack_preset=None,
                head_angle_deg=head_deg,
                level=ControlLevel.AUTONOMOUS,
                now=ts,
            )
        return None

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
