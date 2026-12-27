"""Pruebas de Fases 1-3: ciclo headless, auto-conexión, señales físicas, explorador y rutinas."""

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
    ButtonSignalDetector,
    DeskExplorer,
    LiftTouchDetector,
    SignalEvent,
    VisualSignalDetector,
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


class _HeadlessMockTransport:
    def __init__(self) -> None:
        self.connected = False
        self.drive_calls: list[tuple[float, float, float | None]] = []
        self.head_angles: list[float] = []
        self.lift_heights: list[float] = []
        self.light_presets: list[str] = []
        self.audio_calls = 0
        self._on_telemetry: Callable[[RobotTelemetry], None] | None = None
        self._on_camera: Callable[[Any], None] | None = None
        self._on_button: Callable[[bool], None] | None = None

    def set_button_handler(self, cb: Callable[[bool], None] | None) -> None:
        self._on_button = cb

    def connect(self, on_telemetry, on_camera_frame=None) -> None:
        self.connected = True
        self._on_telemetry = on_telemetry
        self._on_camera = on_camera_frame

    def disconnect(self) -> None:
        self.connected = False

    def emit_telemetry(self, tel: RobotTelemetry) -> None:
        assert self._on_telemetry is not None
        self._on_telemetry(tel)

    def drive_wheels(self, lwheel_speed: float, rwheel_speed: float, duration: float | None = None) -> None:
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
        pass

    def display_frame(self, frame_128x32: np.ndarray) -> None:
        pass

    def play_audio(self, wav_path: str) -> None:
        pass

    def set_volume(self, level_u16: int) -> None:
        pass

    def play_audio_frames(self, frames: list[bytes]) -> None:
        self.audio_calls += 1

    def set_backpack_light(self, spec: Any) -> None:
        self.light_presets.append(getattr(spec, "code", "unknown"))


class _FakeWifiMonitor:
    _allow_mock_autoconnect = True

    def __init__(self, status: str = "disconnected") -> None:
        self.status = status

    def snapshot(self, *, force: bool = False) -> CozmoWifiStatus:
        return CozmoWifiStatus(
            status=self.status,
            interface="wlan0",
            connection="bitxo-cozmo" if self.status == "ready" else None,
            ssid="Cozmo_44D354" if self.status == "ready" else None,
            ipv4="172.31.1.10" if self.status == "ready" else None,
            signal_pct=78 if self.status == "ready" else None,
            raw_state="connected" if self.status == "ready" else "disconnected",
        )


def _tel(
    *,
    x_mm: float = 0.0,
    y_mm: float = 0.0,
    angle_rad: float = 0.0,
    cliff_raw: float = 860.0,
    battery_voltage: float = 4.05,
    lift_height_mm: float = 34.0,
    is_on_charger: bool = False,
) -> RobotTelemetry:
    flags = int(RobotStatusFlag.IS_ON_CHARGER | RobotStatusFlag.IS_CHARGING) if is_on_charger else 0
    return RobotTelemetry(
        timestamp_ms=1000,
        pose=Pose2D(x_mm=x_mm, y_mm=y_mm, angle_rad=angle_rad),
        battery_voltage=battery_voltage,
        cliff_raw=cliff_raw,
        cliff_channels=(cliff_raw, 0.0, 0.0, 0.0),
        head_angle_rad=0.2,
        lift_height_mm=lift_height_mm,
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


class TestPhysicalSignals(unittest.TestCase):
    def test_button_detector_1tap_2tap_3tap_and_long_press(self) -> None:
        det = ButtonSignalDetector(multi_tap_window_s=0.6, long_press_s=1.2)

        # 1 toque tras expirar ventana.
        det.on_button(True, now=1.0)
        det.on_button(False, now=1.1)
        self.assertIsNone(det.poll(now=1.4))
        ev1 = det.poll(now=1.8)
        self.assertIsNotNone(ev1)
        assert ev1 is not None
        self.assertEqual(ev1.signal_code, "button_1tap")

        # 2 toques rápidos.
        det.on_button(True, now=5.0)
        det.on_button(False, now=5.1)
        det.on_button(True, now=5.25)
        det.on_button(False, now=5.35)
        ev2 = det.poll(now=6.1)
        self.assertIsNotNone(ev2)
        assert ev2 is not None
        self.assertEqual(ev2.signal_code, "button_2tap")

        # 3 toques rápidos disparan de inmediato.
        det.on_button(True, now=10.0)
        det.on_button(False, now=10.1)
        det.on_button(True, now=10.2)
        det.on_button(False, now=10.3)
        det.on_button(True, now=10.4)
        ev3 = det.on_button(False, now=10.5)
        self.assertIsNotNone(ev3)
        assert ev3 is not None
        self.assertEqual(ev3.signal_code, "button_3tap")

        # Pulsación larga >= 1,2 s.
        det.on_button(True, now=20.0)
        ev_long = det.poll(now=21.3)
        self.assertIsNotNone(ev_long)
        assert ev_long is not None
        self.assertEqual(ev_long.signal_code, "button_long")
        self.assertIsNone(det.on_button(False, now=21.5))

    def test_visual_detector_camera_cover_and_hand_wave(self) -> None:
        det = VisualSignalDetector(cover_hold_s=0.9, wave_motion_min=9.0, wave_window_s=2.2)
        bright = np.full((60, 80), 120, dtype=np.uint8)
        dark = np.full((60, 80), 10, dtype=np.uint8)

        # Estabiliza brillo ambiente normal.
        det.process_frame(bright, brightness=120.0, now=1.0)
        det.process_frame(bright, brightness=118.0, now=1.2)

        # Cubre la cámara con la palma 1,0 s y retira -> camera_cover.
        self.assertIsNone(det.process_frame(dark, brightness=12.0, now=2.0))
        self.assertIsNone(det.process_frame(dark, brightness=11.0, now=2.5))
        ev_cover = det.process_frame(bright, brightness=115.0, now=3.1)
        self.assertIsNotNone(ev_cover)
        assert ev_cover is not None
        self.assertEqual(ev_cover.signal_code, "camera_cover")

        # Saludo lateral alternando izquierda <-> derecha 4 veces -> camera_wave.
        left_hi = bright.copy()
        left_hi[:, :40] = 220
        right_hi = bright.copy()
        right_hi[:, 40:] = 220

        det.process_frame(bright, brightness=120.0, now=12.0)
        self.assertIsNone(det.process_frame(left_hi, brightness=140.0, now=12.2))
        self.assertIsNone(det.process_frame(right_hi, brightness=140.0, now=12.5))
        self.assertIsNone(det.process_frame(left_hi, brightness=140.0, now=12.8))
        ev_wave = det.process_frame(right_hi, brightness=140.0, now=13.1)
        self.assertIsNotNone(ev_wave)
        assert ev_wave is not None
        self.assertEqual(ev_wave.signal_code, "camera_wave")

    def test_lift_touch_detector_fires_on_deflection_after_settle(self) -> None:
        det = LiftTouchDetector(deflection_mm=5.5, settle_s=0.8)
        evt = det.arm(duration_s=5.0, now=10.0)
        self.assertIsNone(det.process_lift_height(60.0, now=10.3))
        self.assertIsNone(det.process_lift_height(84.0, now=10.9))
        sig = det.process_lift_height(75.0, now=11.1)
        self.assertIsNotNone(sig)
        assert sig is not None
        self.assertEqual(sig.signal_code, "lift_touch")
        self.assertTrue(evt.is_set())


class TestHeadlessLifecycleExplorerAndRoutines(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "headless.db")
        self.db.initialize()

        self.settings = SettingsRepository(self.db)
        self.profiles = SurfaceProfileRepository(self.db)
        self.spatial_repo = SpatialMapRepository(self.db)
        self.oled_repo = OledExpressionRepository(self.db)
        self.state_repo = RobotStateRepository(self.db)
        self.logs = InteractionLogRepository(self.db)
        self.auto_state_repo = AutonomyStateRepository(self.db)
        self.tel_repo = TelemetrySampleRepository(self.db)
        self.ep_repo = BehaviorEpisodeRepository(self.db)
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
        self.guardian.calibrate_surface("mi_escritorio", [860.0] * 25)
        self.transport = _HeadlessMockTransport()
        self.wifi = _FakeWifiMonitor(status="disconnected")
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
            telemetry_repo=self.tel_repo,
            episodes_repo=self.ep_repo,
            robot_state_repo=self.state_repo,
            logs=self.logs,
            translator=self.translator,
            wifi_monitor=self.wifi,  # type: ignore[arg-type]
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
            wifi_monitor=self.wifi,  # type: ignore[arg-type]
        )

    def tearDown(self) -> None:
        self.autonomy.stop()
        self.robot.disconnect()
        self._tmp.cleanup()

    def test_auto_connect_charging_undock_await_signal_and_auto_companion(self) -> None:
        # Sin Wi-Fi permanece offline.
        self.autonomy.tick_once(now=10.0)
        self.assertFalse(self.robot.connected)
        self.assertEqual(self.autonomy.build_state_payload(now=10.0)["lifecycle"]["state"], "offline")

        # Cuando wlan0 pasa a ready, AutoConnectSupervisor conecta automáticamente sin panel web.
        self.wifi.status = "ready"
        self.autonomy.tick_once(now=20.0)
        self.assertTrue(self.robot.connected)

        # Apoyado en base -> entra en CHARGING silencioso (cero orugas, ojos sleepy).
        self.transport.emit_telemetry(_tel(is_on_charger=True, battery_voltage=4.20))
        ep_charge = self.autonomy.tick_once(now=21.0)
        self.assertIsNotNone(ep_charge)
        assert ep_charge is not None
        self.assertEqual(ep_charge.behavior_code, "docked_charging")
        self.assertEqual(self.autonomy.build_state_payload(now=21.0)["lifecycle"]["state"], "charging")
        self.assertEqual(len(self.transport.drive_calls), 0)

        # Al sacarlo de la base sobre la mesa calibrada -> AWAITING_SIGNAL + surface_verified=True.
        self.transport.emit_telemetry(_tel(is_on_charger=False, cliff_raw=855.0))
        ep_await = self.autonomy.tick_once(now=25.0)
        self.assertIsNotNone(ep_await)
        assert ep_await is not None
        self.assertEqual(ep_await.behavior_code, "await_signal_prompt")
        lc = self.autonomy.build_state_payload(now=26.0)["lifecycle"]
        self.assertEqual(lc["state"], "awaiting_signal")
        self.assertTrue(lc["surface_verified"])

        # Sin señal tras 12 s -> pasa automáticamente a COMPANION.
        ep_auto = self.autonomy.tick_once(now=38.0)
        self.assertIsNotNone(ep_auto)
        assert ep_auto is not None
        self.assertEqual(ep_auto.behavior_code, "auto_enter_companion")
        self.assertEqual(self.autonomy.build_state_payload(now=38.0)["lifecycle"]["state"], "active")
        self.assertEqual(self.autonomy.arbitrator.mode, "companion")

        # Si el usuario desconecta manualmente, NO reconecta encima hasta que wlan0 se reinicie.
        self.autonomy.mark_manual_disconnect()
        self.robot.disconnect()
        self.autonomy.tick_once(now=50.0)
        self.assertFalse(self.robot.connected)

        self.wifi.status = "disconnected"
        self.autonomy.tick_once(now=55.0)
        self.wifi.status = "ready"
        self.autonomy.tick_once(now=65.0)
        self.assertTrue(self.robot.connected)

        # Flujo B: reconexión directa ya fuera de la base (offline -> awaiting_signal -> companion).
        self.autonomy.set_mode("focus", react_immediately=False)
        self.transport.emit_telemetry(_tel(is_on_charger=False, cliff_raw=860.0))
        ep_direct = self.autonomy.tick_once(now=66.0)
        self.assertIsNotNone(ep_direct)
        assert ep_direct is not None
        self.assertEqual(ep_direct.behavior_code, "await_signal_prompt")
        self.assertEqual(self.autonomy.build_state_payload(now=67.0)["lifecycle"]["state"], "awaiting_signal")
        ep_direct_auto = self.autonomy.tick_once(now=79.0)
        self.assertIsNotNone(ep_direct_auto)
        assert ep_direct_auto is not None
        self.assertEqual(ep_direct_auto.behavior_code, "auto_enter_companion")
        self.assertEqual(self.autonomy.arbitrator.mode, "companion")

    def test_physical_signal_breaks_await_signal_and_switches_modes(self) -> None:
        self.robot.connect(enable_camera=False, enable_watchdog=False)
        self.transport.emit_telemetry(_tel(is_on_charger=True))
        self.autonomy.tick_once(now=10.0)

        self.transport.emit_telemetry(_tel(is_on_charger=False, cliff_raw=860.0))
        self.autonomy.tick_once(now=12.0)
        self.assertEqual(self.autonomy.build_state_payload(now=12.0)["lifecycle"]["state"], "awaiting_signal")

        # Señal de cámara 'camera_cover' cambia de inmediato a FOCUS saliendo de awaiting_signal.
        action = self.autonomy.handle_physical_signal(
            SignalEvent("camera_cover", "camera", {"held_s": 1.1}), now=13.0
        )
        self.assertEqual(action, "mode_focus")
        self.assertEqual(self.autonomy.arbitrator.mode, "focus")
        self.assertEqual(self.autonomy.build_state_payload(now=13.0)["lifecycle"]["state"], "active")

        # 2 toques en botón lomo -> PLAY.
        action2 = self.autonomy.handle_physical_signal(
            SignalEvent("button_2tap", "button", {"taps": 2}), now=15.0
        )
        self.assertEqual(action2, "mode_play")
        self.assertEqual(self.autonomy.arbitrator.mode, "play")

    def test_desk_explorer_detects_obstacle_and_respects_max_radius(self) -> None:
        self.robot.connect(enable_camera=False, enable_watchdog=False)
        self.transport.emit_telemetry(_tel(x_mm=0.0, y_mm=0.0, cliff_raw=860.0))

        explorer = DeskExplorer(self.robot)
        cancel_evt = threading.Event()

        # Paso 1 (index=1): avanza, pero pose NO cambia (simula choque contra objeto) -> marca obstáculo.
        res = explorer.execute_step(
            max_radius_mm=250.0,
            step_speed_mmps=36.0,
            step_duration_s=0.4,
            cancel_evt=cancel_evt,
        )
        self.assertEqual(res.action, "obstacle_avoid")
        self.assertTrue(res.obstacle_detected)
        self.assertGreaterEqual(self.spatial_map.snapshot()["counts"]["obstacle"], 1)

        # Fuera de radio máximo (x=280 mm mirando +x): gira de vuelta hacia el origen.
        self.transport.emit_telemetry(_tel(x_mm=280.0, y_mm=0.0, angle_rad=0.0, cliff_raw=860.0))
        home_res = explorer.execute_step(
            max_radius_mm=250.0,
            step_speed_mmps=36.0,
            step_duration_s=0.4,
            cancel_evt=cancel_evt,
        )
        self.assertEqual(home_res.action, "return_home_turn")
        self.assertTrue(home_res.executed)

    async def test_routines_auto_transitions_and_ws_acl(self) -> None:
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

        # Viewer NO puede iniciar rutinas L2.
        denied = await self.hub.handle_command(
            {"type": "start_routine", "payload": {"routine": "stretch_dance"}},
            subscriber=sub_viewer,
            principal=viewer,
        )
        self.assertEqual(denied["type"], "error")
        self.assertEqual(denied["payload"]["code"], "FORBIDDEN")

        # Admin conecta y ejecuta stretch_dance (multi-actuador: brazo + cabeza + audio + luces).
        self.wifi.status = "ready"
        await self.hub.handle_command({"type": "robot_connect"}, subscriber=sub_admin, principal=admin)
        self.transport.emit_telemetry(_tel(is_on_charger=False, cliff_raw=860.0))
        self.autonomy.tick_once(now=10.0)

        res = await self.hub.handle_command(
            {"type": "start_routine", "payload": {"routine": "stretch_dance"}},
            subscriber=sub_admin,
            principal=admin,
        )
        self.assertEqual(res["type"], "autonomy_update")
        self.assertGreaterEqual(len(self.transport.lift_heights), 3)
        self.assertGreaterEqual(len(self.transport.head_angles), 3)
        self.assertGreaterEqual(self.transport.audio_calls, 1)

        # Transición automática COMPANION -> PLAY por fatiga continua de escritorio (> 5 min).
        self.autonomy.set_mode("companion", react_immediately=False)
        self.settings.set("autonomy.desk_fatigue_nudge_min", 5.0)
        for t_act in (100.0, 160.0, 220.0, 280.0, 340.0, 400.0, 420.0):
            self.autonomy.perception.record_user_activity(now=t_act)
        self.autonomy.perception.consume_just_arrived()
        ep_fatigue = self.autonomy.tick_once(now=421.0)
        self.assertIsNotNone(ep_fatigue)
        assert ep_fatigue is not None
        self.assertEqual(ep_fatigue.behavior_code, "stretch_dance")
        self.assertEqual(self.autonomy.arbitrator.mode, "play")


if __name__ == "__main__":
    unittest.main()
