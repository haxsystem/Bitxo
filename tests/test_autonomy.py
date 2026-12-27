"""Pruebas de Sub-etapa 3A: esquema v3, árbitro L0-L3, percepción, homeostasis, motor y ACL."""

from __future__ import annotations

import asyncio
import tempfile
import threading
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np

from bitxo.auth import AuthService
from bitxo.autonomy import (
    AutonomyEngine,
    ControlArbitrator,
    ControlLevel,
    HomeostaticEngine,
    PresenceMotionDetector,
)
from bitxo.db import (
    AutonomyStateRepository,
    BehaviorEpisodeRepository,
    Database,
    InteractionLogRepository,
    OledExpressionRepository,
    RobotStateRepository,
    SettingsRepository,
    SpatialMapRepository,
    SurfaceProfileRepository,
    TelemetrySampleRepository,
)
from bitxo.i18n import Translator
from bitxo.robot import (
    BitxoRobotClient,
    CliffSafetyGuardian,
    CozmoWifiStatus,
    OledExpressionEngine,
    Pose2D,
    RobotStatusFlag,
    RobotTelemetry,
    SpatialGuardMap,
)
from bitxo.web import BitxoWebHub


class _AutonomyMockTransport:
    """Transporte determinista sin hardware para validar autonomía y preempción."""

    def __init__(self) -> None:
        self.connected = False
        self.camera_enabled = False
        self.drive_calls: list[tuple[float, float, float | None]] = []
        self.head_angles: list[float] = []
        self.lift_heights: list[float] = []
        self.light_presets: list[str] = []
        self.audio_frames_played: int = 0
        self.oled_frames: int = 0
        self.on_display_hook: Callable[[], None] | None = None
        self._on_telemetry: Callable[[RobotTelemetry], None] | None = None
        self._on_camera: Callable[[Any], None] | None = None

    def connect(
        self,
        on_telemetry: Callable[[RobotTelemetry], None],
        on_camera_frame: Callable[[Any], None] | None = None,
    ) -> None:
        self.connected = True
        self._on_telemetry = on_telemetry
        self._on_camera = on_camera_frame

    def disconnect(self) -> None:
        self.connected = False

    def emit_telemetry(self, tel: RobotTelemetry) -> None:
        assert self._on_telemetry is not None
        self._on_telemetry(tel)

    def drive_wheels(
        self, lwheel_speed: float, rwheel_speed: float, duration: float | None = None
    ) -> None:
        self.drive_calls.append((lwheel_speed, rwheel_speed, duration))

    def stop_all_motors(self) -> None:
        pass

    def set_head_angle(self, angle_rad: float) -> None:
        self.head_angles.append(angle_rad)

    def set_lift_height(self, height_mm: float) -> None:
        self.lift_heights.append(height_mm)

    def set_head_light(self, enable: bool) -> None:
        pass

    def enable_camera(self, enable: bool, color: bool = False) -> None:
        self.camera_enabled = enable

    def display_frame(self, frame_128x32: np.ndarray) -> None:
        self.oled_frames += 1
        if self.on_display_hook is not None:
            self.on_display_hook()

    def play_audio(self, wav_path: str) -> None:
        pass

    def set_volume(self, level_u16: int) -> None:
        pass

    def play_audio_frames(self, frames: list[bytes]) -> None:
        self.audio_frames_played += len(frames)

    def set_backpack_light(self, spec: Any) -> None:
        self.light_presets.append(getattr(spec, "code", "unknown"))


def _make_tel(
    *,
    battery_voltage: float = 4.05,
    is_on_charger: bool = False,
    cliff_raw: float = 860.0,
) -> RobotTelemetry:
    flags = (
        int(RobotStatusFlag.IS_ON_CHARGER | RobotStatusFlag.IS_CHARGING)
        if is_on_charger
        else 0
    )
    return RobotTelemetry(
        timestamp_ms=500,
        pose=Pose2D(x_mm=0.0, y_mm=0.0, angle_rad=0.0),
        battery_voltage=battery_voltage,
        cliff_raw=cliff_raw,
        cliff_channels=(cliff_raw, 0.0, 0.0, 0.0),
        head_angle_rad=0.0,
        lift_height_mm=32.0,
        lwheel_speed_mmps=0.0,
        rwheel_speed_mmps=0.0,
        accel_x=0.0,
        accel_y=0.0,
        accel_z=8700.0,
        gyro_x=0.0,
        gyro_y=0.0,
        gyro_z=0.0,
        status_flags=flags,
    )


class TestMigrationV3AndRepositories(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "autonomy.db")
        self.db.initialize()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_schema_v3_idempotent_and_repositories(self) -> None:
        # Ejecutar initialize() dos veces debe ser idempotente.
        self.db.initialize()

        state_repo = AutonomyStateRepository(self.db)
        st = state_repo.get()
        self.assertTrue(st.enabled)
        self.assertEqual(st.mode, "companion")

        state_repo.save(
            enabled=True,
            mode="play",
            energy=0.72,
            curiosity=0.81,
            boredom=0.22,
            affinity=0.68,
            desk_fatigue_min=15.5,
        )
        state_repo.increment_counters(episodes_delta=2, helped_delta=1)
        updated = state_repo.get()
        self.assertEqual(updated.mode, "play")
        self.assertAlmostEqual(updated.curiosity, 0.81, places=2)
        self.assertEqual(updated.total_episodes, 2)
        self.assertEqual(updated.helped_count, 1)

        # Retención automática en microSD para telemetry_samples.
        tel_repo = TelemetrySampleRepository(self.db)
        batch = [
            {
                "sampled_at": f"2026-12-26 15:00:{i:02d}",
                "battery_volts": 4.0 + i * 0.01,
                "cliff_ir": 860.0,
                "head_angle_deg": 10.0,
                "lift_height_mm": 32.0,
                "is_on_charger": 0,
                "is_picked_up": 0,
                "motion_score": 2.5,
                "presence_detected": 1,
                "brightness": 115.0,
                "active_mode": "companion",
                "control_level": "L3",
                "energy": 0.85,
                "curiosity": 0.55,
                "boredom": 0.15,
                "affinity": 0.60,
                "desk_fatigue_min": 5.0,
            }
            for i in range(12)
        ]
        tel_repo.record_batch(batch, max_rows=5)
        self.assertEqual(tel_repo.count(), 5)
        recent_samples = tel_repo.recent(limit=10)
        self.assertEqual(len(recent_samples), 5)
        self.assertEqual(recent_samples[0]["sampled_at"], "2026-12-26 15:00:11")
        self.assertEqual(recent_samples[1]["sampled_at"], "2026-12-26 15:00:10")

        # Ciclo de vida de episodios + feedback.
        ep_repo = BehaviorEpisodeRepository(self.db)
        ep_id = ep_repo.start_episode(
            episode_type="fatigue_nudge",
            behavior_code="desk_fatigue_check",
            layer="deterministic",
            mode="companion",
            trigger_reason="desk_fatigue_threshold",
            summary_key="autonomy.episode.desk_fatigue_check",
            summary_params={"minutes": 45},
            context={"energy": 0.8},
        )
        ep_repo.finish_episode(ep_id, outcome="completed", duration_ms=140)
        ep = ep_repo.set_feedback(ep_id, feedback="helped", reward_score=1.0)
        self.assertIsNotNone(ep)
        assert ep is not None
        self.assertEqual(ep.outcome, "completed")
        self.assertEqual(ep.user_feedback, "helped")
        self.assertEqual(ep.reward_score, 1.0)
        self.assertEqual(ep.summary_params["minutes"], 45)


class TestControlArbitrator(unittest.TestCase):
    def test_strict_priority_and_fast_manual_preemption(self) -> None:
        arb = ControlArbitrator(mode="companion", enabled=True, default_manual_lease_s=15.0)
        self.assertEqual(arb.current_level(now=100.0), ControlLevel.AUTONOMOUS)

        cancel_evt = arb.begin_slot(ControlLevel.AUTONOMOUS, "L3:test_action", now=100.0)
        self.assertIsNotNone(cancel_evt)
        assert cancel_evt is not None
        self.assertFalse(cancel_evt.is_set())

        # Preempción manual L1 debe ser <50 ms y señalar cancel_event inmediatamente.
        latency_ms = arb.request_manual_override("drive_start", now=101.0)
        self.assertLess(latency_ms, 50.0)
        self.assertTrue(cancel_evt.is_set())
        self.assertEqual(arb.last_interrupt_reason, "interrupted_manual")
        self.assertEqual(arb.current_level(now=101.5), ControlLevel.MANUAL_OVERRIDE)
        self.assertFalse(arb.can_run(ControlLevel.AUTONOMOUS, now=101.5))

        # Liberar anticipadamente devuelve el turno a L3.
        arb.end_slot("L3:test_action")
        arb.release_manual_override()
        self.assertEqual(arb.current_level(now=102.0), ControlLevel.AUTONOMOUS)

        # Seguridad L0 bloquea todo L1-L3.
        arb.notify_safety_reflex("cliff_detected", hold_s=5.0, now=105.0)
        self.assertEqual(arb.current_level(now=106.0), ControlLevel.SAFETY_REFLEX)
        self.assertFalse(arb.can_run(ControlLevel.MANUAL_OVERRIDE, now=106.0))
        self.assertFalse(arb.can_run(ControlLevel.AUTONOMOUS, now=106.0))
        self.assertEqual(arb.current_level(now=111.0), ControlLevel.AUTONOMOUS)

        # Modo manual_only y enabled=False bloquean L2/L3.
        arb.set_mode("manual_only")
        self.assertFalse(arb.can_run(ControlLevel.AUTONOMOUS, now=112.0))
        arb.set_mode("companion")
        arb.set_enabled(False)
        self.assertFalse(arb.can_run(ControlLevel.AUTONOMOUS, now=112.0))


class TestPresenceMotionAndHomeostasis(unittest.TestCase):
    def test_zones_ego_motion_suppression_and_arrival(self) -> None:
        det = PresenceMotionDetector(
            motion_threshold=8.0,
            presence_hold_s=60.0,
            absence_greet_s=120.0,
            session_reset_absence_s=240.0,
        )
        base = np.full((60, 80), 80, dtype=np.uint8)
        det.process_frame(base, brightness=110.0, now=10.0)

        # Movimiento en el tercio derecho -> zona "right" y presencia + just_arrived.
        right_mov = base.copy()
        right_mov[:, 54:] = 180
        snap = det.process_frame(right_mov, brightness=115.0, now=11.0)
        self.assertTrue(snap.presence_detected)
        self.assertEqual(snap.motion_zone, "right")
        self.assertEqual(snap.lighting_level, "normal")
        self.assertTrue(det.consume_just_arrived())
        self.assertFalse(det.consume_just_arrived())

        # Ego-movimiento: mientras el robot se mueve, no debe marcar zona ni presencia falsa.
        ego_frame = np.full((60, 80), 220, dtype=np.uint8)
        ego_snap = det.process_frame(ego_frame, brightness=120.0, robot_moving=True, now=12.0)
        self.assertEqual(ego_snap.motion_zone, "none")

        # Ventana de asentamiento (0,85 s) ignora frames inmediatos post-movimiento.
        settle_snap = det.process_frame(base, brightness=120.0, robot_moving=False, now=12.5)
        self.assertEqual(settle_snap.motion_zone, "none")

        # Tras ausencia prolongada (> absence_greet_s), nueva actividad dispara just_arrived.
        det.process_frame(base, brightness=110.0, now=200.0)
        left_mov = base.copy()
        left_mov[:, :26] = 200
        back_snap = det.process_frame(left_mov, brightness=110.0, now=201.0)
        self.assertEqual(back_snap.motion_zone, "left")
        self.assertTrue(back_snap.just_arrived)

    def test_adaptive_iso_noise_floor_rejects_static_camera_noise(self) -> None:
        det = PresenceMotionDetector(motion_threshold=4.5, presence_hold_s=60.0)
        rng = np.random.default_rng(42)
        for idx in range(12):
            # Simula escena completamente quieta con ruido ISO ~3,8 por frame.
            noisy = np.clip(120 + rng.normal(0.0, 3.2, size=(60, 80)), 0, 255).astype(np.uint8)
            snap = det.process_frame(noisy, brightness=120.0, now=10.0 + idx * 0.5)
        self.assertFalse(snap.presence_detected)
        self.assertGreater(snap.noise_floor, 2.0)
        self.assertLess(snap.motion_score, 1.5)

        # Movimiento humano real sobre el mismo ruido ISO sí dispara presencia y zona.
        moving = np.full((60, 80), 120, dtype=np.uint8)
        moving[:, 54:] = 220
        hit = det.process_frame(moving, brightness=125.0, now=20.0)
        self.assertTrue(hit.presence_detected)
        self.assertEqual(hit.motion_zone, "right")

    def test_homeostasis_modes_and_feedback(self) -> None:
        h = HomeostaticEngine(energy=0.9, curiosity=0.5, boredom=0.2, affinity=0.6)
        focus_snap = h.step(
            dt_s=60.0,
            mode="focus",
            battery_percent=85,
            is_on_charger=False,
            presence_detected=True,
            motion_score=10.0,
            desk_session_min=10.0,
            fatigue_nudge_min=45.0,
        )
        self.assertEqual(focus_snap.mood, "focused_calm")

        fatigue_snap = h.step(
            dt_s=10.0,
            mode="companion",
            battery_percent=80,
            is_on_charger=False,
            presence_detected=True,
            motion_score=2.0,
            desk_session_min=50.0,
            fatigue_nudge_min=45.0,
        )
        self.assertEqual(fatigue_snap.mood, "caring_nudge")

        fb_snap = h.on_user_feedback("helped")
        self.assertGreater(fb_snap.affinity, 0.6)
        self.assertEqual(fb_snap.desk_fatigue_min, 0.0)

        # Micro-vida pasiva NO borra el aburrimiento; solo boredom_vent lo descarga.
        h2 = HomeostaticEngine(energy=0.85, curiosity=0.5, boredom=0.35, affinity=0.6)
        h2.on_episode_completed("micro_life")
        self.assertAlmostEqual(h2.snapshot().boredom, 0.35, places=3)
        h2.on_episode_completed("boredom_vent")
        self.assertLess(h2.snapshot().boredom, 0.1)


class TestAutonomyEngineAndHubACL(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "autonomy_hub.db")
        self.db.initialize()

        self.settings = SettingsRepository(self.db)
        self.profiles = SurfaceProfileRepository(self.db)
        self.spatial_repo = SpatialMapRepository(self.db)
        self.oled_repo = OledExpressionRepository(self.db)
        self.state_repo = RobotStateRepository(self.db)
        self.logs = InteractionLogRepository(self.db)
        self.auto_state_repo = AutonomyStateRepository(self.db)
        self.tel_samples_repo = TelemetrySampleRepository(self.db)
        self.episodes_repo = BehaviorEpisodeRepository(self.db)
        self.translator = Translator("es-419", strict=True)
        self.auth = AuthService(self.db, self.settings)

        self.oled = OledExpressionEngine(self.oled_repo)
        self.spatial_map = SpatialGuardMap(
            cell_size_mm=self.settings.get_float("safety.cell_size_mm"),
            cliff_margin_mm=self.settings.get_float("safety.cliff_margin_mm"),
            sensor_front_offset_mm=self.settings.get_float("safety.sensor_front_offset_mm"),
            repository=self.spatial_repo,
        )
        self.guardian = CliffSafetyGuardian(
            settings=self.settings,
            surface_profiles=self.profiles,
            spatial_map=self.spatial_map,
        )
        self.transport = _AutonomyMockTransport()
        self.robot = BitxoRobotClient(
            transport=self.transport,
            guardian=self.guardian,
            oled=self.oled,
            settings=self.settings,
            logs=self.logs,
            translator=self.translator,
        )
        self.autonomy = AutonomyEngine(
            robot=self.robot,
            settings=self.settings,
            autonomy_state_repo=self.auto_state_repo,
            telemetry_repo=self.tel_samples_repo,
            episodes_repo=self.episodes_repo,
            robot_state_repo=self.state_repo,
            logs=self.logs,
            translator=self.translator,
        )
        self.hub = BitxoWebHub(
            robot=self.robot,
            settings=self.settings,
            oled_repo=self.oled_repo,
            robot_state_repo=self.state_repo,
            logs=self.logs,
            translator=self.translator,
            auth=self.auth,
            autonomy=self.autonomy,
        )

    def tearDown(self) -> None:
        self.autonomy.stop()
        self.robot.disconnect()
        self._tmp.cleanup()

    def test_deterministic_engine_charger_safety_interruption_and_feedback(self) -> None:
        self.robot.connect(enable_camera=False, enable_watchdog=False)
        self.transport.emit_telemetry(_make_tel(battery_voltage=4.15, is_on_charger=True))

        # En la base de carga entra en descanso silencioso (docked_charging) sin mover orugas.
        charge_ep = self.autonomy.tick_once(now=95.0)
        self.assertIsNotNone(charge_ep)
        assert charge_ep is not None
        self.assertEqual(charge_ep.behavior_code, "docked_charging")
        self.assertEqual(len(self.transport.drive_calls), 0)

        # Fuera de la base, llegada al escritorio -> saluda irónicamente sin mover orugas.
        self.settings.set("autonomy.await_signal_timeout_s", 0.0)
        self.transport.emit_telemetry(_make_tel(battery_voltage=4.05, is_on_charger=False))
        self.autonomy.perception.record_user_activity(now=100.0)
        ep = self.autonomy.tick_once(now=101.0)
        self.assertIsNotNone(ep)
        assert ep is not None
        self.assertEqual(ep.behavior_code, "welcome_back_ironic")
        self.assertEqual(ep.outcome, "completed")
        self.assertEqual(len(self.transport.drive_calls), 0)

        # Interrupción manual durante ejecución registra outcome interrupted_manual.
        def _preempt_mid_display() -> None:
            self.autonomy.notify_manual_interaction("set_head")

        self.transport.on_display_hook = _preempt_mid_display
        interrupted_ep = self.autonomy.trigger_manual_nudge()
        self.transport.on_display_hook = None
        self.assertIsNotNone(interrupted_ep)
        assert interrupted_ep is not None
        self.assertEqual(interrupted_ep.outcome, "interrupted_manual")
        self.assertEqual(interrupted_ep.reward_score, -0.25)

        # Feedback "focus_now" cambia automáticamente a modo focus y aplica focus_indigo.
        updated = self.autonomy.record_feedback(ep.id, "focus_now")
        self.assertEqual(updated.user_feedback, "focus_now")
        self.assertEqual(self.autonomy.arbitrator.mode, "focus")
        self.assertIn("focus_indigo", self.transport.light_presets)

        # Muestreo de telemetría agrupado en lotes de 3 muestras.
        self.settings.set("autonomy.telemetry_sample_interval_s", 2.0)
        self.autonomy.tick_once(now=200.0)
        self.autonomy.tick_once(now=203.0)
        self.autonomy.tick_once(now=206.0)
        self.assertGreaterEqual(self.tel_samples_repo.count(), 3)

        # En Modo Foco nunca se reproduce audio SFX, solo parpadeo silencioso.
        self.autonomy.set_mode("focus", react_immediately=False)
        self.autonomy.arbitrator.release_manual_override()
        audio_before = self.transport.audio_frames_played
        self.settings.set("autonomy.micro_life_min_interval_s", 5.0)
        focus_ep = self.autonomy.tick_once(now=260.0)
        self.assertIsNotNone(focus_ep)
        assert focus_ep is not None
        self.assertEqual(focus_ep.behavior_code, "quiet_focus_blink")
        self.assertEqual(self.transport.audio_frames_played, audio_before)

        # Cambiar a modo 'play' libera bloqueo manual y reacciona al instante con brazo y sonido.
        self.autonomy.notify_manual_interaction("play_sfx", lease_s=4.0)
        lifts_before = len(self.transport.lift_heights)
        self.autonomy.set_mode("play", react_immediately=True)
        self.assertGreater(len(self.transport.lift_heights), lifts_before)
        self.assertEqual(self.autonomy.arbitrator.snapshot().manual_lease_remaining_s, 0.0)

        # Batería crítica fuera del cargador activa dramatismo de batería baja.
        self.autonomy.set_mode("companion", react_immediately=False)
        self.transport.emit_telemetry(_make_tel(battery_voltage=3.45, is_on_charger=False))
        for t_step in (270.0, 271.0, 272.0, 273.0, 274.0, 275.0):
            low_ep = self.autonomy.tick_once(now=t_step)
            if low_ep is not None and low_ep.behavior_code == "dramatic_battery_warning":
                break
        self.assertIsNotNone(low_ep)
        assert low_ep is not None
        self.assertEqual(low_ep.behavior_code, "dramatic_battery_warning")

        # Al desconectar, limpia latest_telemetry y deja de grabar muestras offline repetidas.
        self.autonomy.flush_telemetry_samples()
        count_before_disc = self.tel_samples_repo.count()
        self.robot.disconnect()
        self.assertIsNone(self.robot.latest_telemetry)
        self.autonomy.tick_once(now=300.0)
        self.autonomy.tick_once(now=315.0)
        self.autonomy.tick_once(now=330.0)
        self.autonomy.flush_telemetry_samples()
        self.assertEqual(self.tel_samples_repo.count(), count_before_disc)

    async def test_hub_acl_enforcement_and_manual_preemption(self) -> None:
        self.hub.attach_loop(asyncio.get_running_loop())

        _, admin = self.auth.bootstrap_admin(
            username="admin", display_name="Admin", password="PasswordSegura123"
        )
        self.auth.create_user(
            username="viewer1",
            display_name="Viewer",
            password="PasswordViewer123",
            role_codes=["viewer"],
            actor=admin,
        )
        _, viewer = self.auth.authenticate_password(
            username="viewer1", password="PasswordViewer123"
        )

        sub_viewer = self.hub.register_subscriber("v1", locale="es-419", principal=viewer)
        sub_admin = self.hub.register_subscriber("a1", locale="es-419", principal=admin)

        # Viewer recibe FORBIDDEN en los 5 comandos de autonomía.
        for cmd in (
            {"type": "set_autonomy_mode", "payload": {"mode": "focus"}},
            {"type": "set_autonomy_enabled", "payload": {"enabled": False}},
            {"type": "autonomy_release_manual", "payload": {}},
            {"type": "autonomy_feedback", "payload": {"episode_id": 1, "feedback": "helped"}},
            {"type": "autonomy_trigger_nudge", "payload": {}},
        ):
            res = await self.hub.handle_command(cmd, subscriber=sub_viewer, principal=viewer)
            self.assertEqual(res["type"], "error")
            self.assertEqual(res["payload"]["code"], "FORBIDDEN")

        # Admin cambia modo -> recibe autonomy_update y snapshot contiene sección autonomy.
        mode_res = await self.hub.handle_command(
            {"type": "set_autonomy_mode", "payload": {"mode": "play"}},
            subscriber=sub_admin,
            principal=admin,
        )
        self.assertEqual(mode_res["type"], "autonomy_update")
        self.assertEqual(mode_res["payload"]["arbitrator"]["mode"], "play")

        snap = self.hub.build_snapshot_payload("es-419", principal=admin)
        self.assertIn("autonomy", snap)
        self.assertEqual(snap["autonomy"]["arbitrator"]["mode"], "play")

        # Conectar robot y enviar set_head manual -> preempción inmediata L3 -> L1.
        await self.hub.handle_command({"type": "robot_connect"}, subscriber=sub_admin, principal=admin)
        await self.hub.handle_command(
            {"type": "set_head", "payload": {"angle_deg": 15}},
            subscriber=sub_admin,
            principal=admin,
        )
        arb_snap = self.autonomy.arbitrator.snapshot()
        self.assertEqual(arb_snap.level, ControlLevel.MANUAL_OVERRIDE)
        self.assertGreater(arb_snap.manual_lease_remaining_s, 0.0)
        self.assertEqual(arb_snap.last_override_source, "set_head")

        # Liberar control manual devuelve el turno a L3.
        rel = await self.hub.handle_command(
            {"type": "autonomy_release_manual"},
            subscriber=sub_admin,
            principal=admin,
        )
        self.assertEqual(rel["payload"]["arbitrator"]["level_code"], "L3")

        # play_sfx usa lease corto (<= 4 s) en lugar de bloquear 20 s completos.
        await self.hub.handle_command(
            {"type": "play_sfx", "payload": {"effect": "curious_beep"}},
            subscriber=sub_admin,
            principal=admin,
        )
        sfx_lease = self.autonomy.arbitrator.snapshot().manual_lease_remaining_s
        self.assertGreater(sfx_lease, 0.0)
        self.assertLessEqual(sfx_lease, 4.1)

        # Toggle booleano allow_safe_movement editable desde el panel web.
        await self.hub.handle_command(
            {
                "type": "update_setting",
                "payload": {"key": "autonomy.allow_safe_movement", "value": True},
            },
            subscriber=sub_admin,
            principal=admin,
        )
        self.assertTrue(bool(self.settings.get("autonomy.allow_safe_movement")))

        # Si el monitor Wi-Fi explícito reporta wlan0 desconectado, robot_connect devuelve WIFI_DISCONNECTED.
        class _OfflineWifiMonitor:
            def snapshot(self, *, force: bool = False) -> CozmoWifiStatus:
                return CozmoWifiStatus(
                    status="disconnected",
                    interface="wlan0",
                    connection=None,
                    ssid=None,
                    ipv4=None,
                    signal_pct=None,
                    raw_state="disconnected",
                )

        hub_wifi = BitxoWebHub(
            robot=self.robot,
            settings=self.settings,
            oled_repo=self.oled_repo,
            robot_state_repo=self.state_repo,
            logs=self.logs,
            translator=self.translator,
            auth=self.auth,
            autonomy=self.autonomy,
            wifi_monitor=_OfflineWifiMonitor(),  # type: ignore[arg-type]
        )
        hub_wifi.attach_loop(asyncio.get_running_loop())
        sub_wifi = hub_wifi.register_subscriber("w1", locale="es-419", principal=admin)
        err_wifi = await hub_wifi.handle_command(
            {"type": "robot_connect"}, subscriber=sub_wifi, principal=admin
        )
        self.assertEqual(err_wifi["type"], "error")
        self.assertEqual(err_wifi["payload"]["code"], "WIFI_DISCONNECTED")


if __name__ == "__main__":
    unittest.main()
