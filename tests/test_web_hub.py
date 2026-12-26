"""Pruebas del hub WebSocket, backpressure de cámara, ACL por token y comandos seguros."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np

from bitxo.db import (
    Database,
    InteractionLogRepository,
    OledExpressionRepository,
    RobotStateRepository,
    SettingsRepository,
    SpatialMapRepository,
    SurfaceProfileRepository,
)
from bitxo.i18n import Translator
from bitxo.robot import (
    BitxoRobotClient,
    CliffSafetyGuardian,
    OledExpressionEngine,
    Pose2D,
    RobotTelemetry,
    SpatialGuardMap,
)
from bitxo.web import (
    BitxoWebHub,
    validate_editable_setting,
    verify_access_token,
)


class _WebMockTransport:
    """Doble determinista para probar BitxoWebHub sin hardware físico."""

    def __init__(self) -> None:
        self.connected = False
        self.camera_enabled = False
        self.head_light_on = False
        self.last_head_rad: float | None = None
        self.last_lift_mm: float | None = None
        self.stop_calls = 0
        self.drive_calls: list[tuple[float, float, float | None]] = []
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
        self.camera_enabled = False

    def emit_telemetry(self, tel: RobotTelemetry) -> None:
        assert self._on_telemetry is not None
        self._on_telemetry(tel)

    def emit_camera(self, brightness: float = 120.0) -> None:
        assert self._on_camera is not None
        self._on_camera(
            {
                "jpeg_bytes": b"\xff\xd8\xff\xd9",
                "width": 320,
                "height": 240,
                "brightness": brightness,
            }
        )

    def drive_wheels(
        self, lwheel_speed: float, rwheel_speed: float, duration: float | None = None
    ) -> None:
        self.drive_calls.append((lwheel_speed, rwheel_speed, duration))

    def stop_all_motors(self) -> None:
        self.stop_calls += 1

    def set_head_angle(self, angle_rad: float) -> None:
        self.last_head_rad = angle_rad

    def set_lift_height(self, height_mm: float) -> None:
        self.last_lift_mm = height_mm

    def set_head_light(self, enable: bool) -> None:
        self.head_light_on = enable

    def enable_camera(self, enable: bool, color: bool = False) -> None:
        self.camera_enabled = enable

    def display_frame(self, frame_128x32: np.ndarray) -> None:
        pass

    def play_audio(self, wav_path: str) -> None:
        pass

    def set_volume(self, level_u16: int) -> None:
        pass

    def play_audio_frames(self, frames: list[bytes]) -> None:
        pass

    def set_backpack_light(self, spec: Any) -> None:
        pass


def _telemetry(x_mm: float = 0.0, cliff_raw: float = 865.0) -> RobotTelemetry:
    return RobotTelemetry(
        timestamp_ms=100,
        pose=Pose2D(x_mm=x_mm, y_mm=0.0, angle_rad=0.0),
        battery_voltage=4.01,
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
    )


class TestWebProtocolAndSecurity(unittest.TestCase):
    def test_access_token_verification(self) -> None:
        # Denegación por defecto: sin token esperado o sin token provisto siempre retorna False.
        self.assertFalse(verify_access_token(None, None))
        self.assertTrue(verify_access_token("secreto-123", "secreto-123"))
        self.assertFalse(verify_access_token("secreto-123", None))
        self.assertFalse(verify_access_token("secreto-123", "otro"))

    def test_fastapi_app_module_does_not_stringify_local_websocket_annotations(self) -> None:
        # Evita regresión donde `from __future__ import annotations` + imports locales
        # impedía a FastAPI resolver `websocket: WebSocket` y devolvía 403 Forbidden.
        app_src = (
            Path(__file__).resolve().parent.parent / "src" / "bitxo" / "web" / "app.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("from __future__ import annotations", app_src)

    def test_editable_settings_allowlist_and_bounds(self) -> None:
        self.assertEqual(validate_editable_setting("safety.max_drive_speed_mmps", 50), 50.0)
        self.assertEqual(validate_editable_setting("camera.stream_max_fps", "10"), 10)
        self.assertEqual(validate_editable_setting("locale", "en-US"), "en-US")

        with self.assertRaises(PermissionError):
            validate_editable_setting("ai.provider", "openai")
        with self.assertRaises(ValueError):
            validate_editable_setting("safety.max_drive_speed_mmps", 500)
        with self.assertRaises(ValueError):
            validate_editable_setting("locale", "fr-FR")


class TestBitxoWebHub(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "web.db")
        self.db.initialize()

        self.settings = SettingsRepository(self.db)
        self.profiles = SurfaceProfileRepository(self.db)
        self.spatial_repo = SpatialMapRepository(self.db)
        self.oled_repo = OledExpressionRepository(self.db)
        self.state_repo = RobotStateRepository(self.db)
        self.logs = InteractionLogRepository(self.db)
        self.translator = Translator("es-419", strict=True)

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
        self.transport = _WebMockTransport()
        self.robot = BitxoRobotClient(
            transport=self.transport,
            guardian=self.guardian,
            oled=self.oled,
            settings=self.settings,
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
        )

    def tearDown(self) -> None:
        self.robot.disconnect()
        self._tmp.cleanup()

    async def test_commands_backpressure_and_live_safety_alerts(self) -> None:
        self.hub.attach_loop(asyncio.get_running_loop())
        sub = self.hub.register_subscriber("cli-1", locale="es-419")

        # Heartbeat y rechazo explícito cuando Cozmo está desconectado.
        pong = await self.hub.handle_command({"type": "ping", "payload": {"client_ts": 99}}, subscriber=sub)
        self.assertEqual(pong["type"], "pong")
        self.assertEqual(pong["payload"]["client_ts"], 99)

        offline_err = await self.hub.handle_command(
            {"type": "drive_step", "payload": {"direction": "forward"}}, subscriber=sub
        )
        self.assertEqual(offline_err["type"], "error")
        self.assertEqual(offline_err["payload"]["code"], "ROBOT_NOT_CONNECTED")

        # Conectar Cozmo activa cámara y difunde snapshot.
        snap = await self.hub.handle_command({"type": "robot_connect"}, subscriber=sub)
        self.assertEqual(snap["type"], "state_snapshot")
        self.assertTrue(self.robot.connected)
        self.assertTrue(self.transport.camera_enabled)

        # Calibra superficie y valida control seguro.
        self.guardian.calibrate_surface("mesa_web", [865.0] * 25)
        self.transport.emit_telemetry(_telemetry(x_mm=0.0, cliff_raw=865.0))
        await asyncio.sleep(0.01)

        drive_ack = await self.hub.handle_command(
            {"type": "drive_step", "payload": {"direction": "forward"}}, subscriber=sub
        )
        self.assertEqual(drive_ack["type"], "ack")
        self.assertEqual(len(self.transport.drive_calls), 1)

        # Control continuo Hold-to-Drive: 1er drive_start envía 1 paquete, renovación no reenvía UDP.
        calls_before = len(self.transport.drive_calls)
        start_1 = await self.hub.handle_command(
            {"type": "drive_start", "payload": {"direction": "left"}}, subscriber=sub
        )
        self.assertEqual(start_1["type"], "ack")
        self.assertEqual(len(self.transport.drive_calls), calls_before + 1)
        start_renew = await self.hub.handle_command(
            {"type": "drive_start", "payload": {"direction": "left"}}, subscriber=sub
        )
        self.assertEqual(start_renew["type"], "ack")
        self.assertEqual(len(self.transport.drive_calls), calls_before + 1)
        stops_before = self.transport.stop_calls
        stop_ack = await self.hub.handle_command({"type": "drive_stop"}, subscriber=sub)
        self.assertEqual(stop_ack["type"], "ack")
        self.assertEqual(self.transport.stop_calls, stops_before + 1)

        # Expresión OLED, cabeza, brazo y actualización dinámica del margen de geocerca.
        oled_evt = await self.hub.handle_command(
            {"type": "set_expression", "payload": {"name": "sarcastic"}}, subscriber=sub
        )
        self.assertEqual(oled_evt["type"], "oled_update")
        self.assertEqual(oled_evt["payload"]["current"], "sarcastic")

        await self.hub.handle_command({"type": "set_head", "payload": {"angle_deg": 20}}, subscriber=sub)
        self.assertIsNotNone(self.transport.last_head_rad)
        await self.hub.handle_command({"type": "set_lift", "payload": {"height_mm": 60}}, subscriber=sub)
        self.assertEqual(self.transport.last_lift_mm, 60.0)

        await self.hub.handle_command(
            {"type": "update_setting", "payload": {"key": "safety.cliff_margin_mm", "value": 95}},
            subscriber=sub,
        )
        self.assertEqual(self.spatial_map.cliff_margin_mm, 95.0)

        # Backpressure de cámara: múltiples frames seguidos solo retienen el más reciente.
        for idx in range(5):
            self.hub.broadcast_camera({"frame_seq": idx + 1, "jpeg_base64": "AA=="})
        self.assertEqual(sub.dropped_frames, 4)
        latest_cam = sub.pop_camera()
        self.assertIsNotNone(latest_cam)
        assert latest_cam is not None
        self.assertEqual(latest_cam["payload"]["frame_seq"], 5)

        # Luz IR automática en poca luz al emitir frame real de cámara (hilo codificador dedicado).
        self.settings.set("camera.stream_max_fps", 15)
        self.transport.emit_camera(brightness=20.0)
        await asyncio.sleep(0.08)
        self.assertTrue(self.transport.head_light_on)

        # Caída súbita de IR dispara alerta de seguridad en vivo por WebSocket.
        while not sub.event_queue.empty():
            sub.event_queue.get_nowait()
        self.transport.emit_telemetry(_telemetry(x_mm=80.0, cliff_raw=90.0))
        await asyncio.sleep(0.05)

        received_types = []
        while not sub.event_queue.empty():
            received_types.append(sub.event_queue.get_nowait()["type"])
        self.assertIn("safety_alert", received_types)
        self.assertIn("map_update", received_types)

        # Limpiar mapa y liberar emergencia.
        await self.hub.handle_command({"type": "clear_emergency"}, subscriber=sub)
        self.assertFalse(self.guardian.emergency_latched)
        await self.hub.handle_command({"type": "clear_map"}, subscriber=sub)
        self.assertEqual(self.spatial_map.snapshot()["counts"]["cliff"], 0)

        # Simula pérdida de enlace (COZMO 01 / timeout de telemetría): marca desconectado y avisa al panel.
        while not sub.event_queue.empty():
            sub.event_queue.get_nowait()
        self.robot._handle_unexpected_disconnect("telemetry_timeout_4.5s")
        await asyncio.sleep(0.02)
        self.assertFalse(self.robot.connected)
        disconnect_events = []
        while not sub.event_queue.empty():
            disconnect_events.append(sub.event_queue.get_nowait()["type"])
        self.assertIn("safety_alert", disconnect_events)
        self.assertIn("state_snapshot", disconnect_events)

    async def test_rapid_oled_clicks_coalesce_to_latest_expression(self) -> None:
        self.hub.attach_loop(asyncio.get_running_loop())
        sub = self.hub.register_subscriber("cli-oled", locale="es-419")
        await self.hub.handle_command({"type": "robot_connect"}, subscriber=sub)

        # Bloquea momentáneamente display_frame para disparar clics concurrentes.
        import threading

        gate = threading.Event()
        entered = threading.Event()
        orig_display = self.transport.display_frame

        def _slow_first_display(frame: np.ndarray) -> None:
            if not entered.is_set():
                entered.set()
                gate.wait(timeout=1.0)
            orig_display(frame)

        self.transport.display_frame = _slow_first_display  # type: ignore[method-assign]

        t1 = asyncio.create_task(
            self.hub.handle_command(
                {"type": "set_expression", "payload": {"name": "sarcastic"}}, subscriber=sub
            )
        )
        await asyncio.to_thread(entered.wait, 1.0)

        # Clics intermedios rápidos: deben coalescer y terminar en "amused".
        r2 = await self.hub.handle_command(
            {"type": "set_expression", "payload": {"name": "side_eye"}}, subscriber=sub
        )
        r3 = await self.hub.handle_command(
            {"type": "set_expression", "payload": {"name": "amused"}}, subscriber=sub
        )
        self.assertEqual(r2["type"], "ack")
        self.assertEqual(r3["payload"]["queued"], "amused")

        gate.set()
        final_evt = await t1
        self.assertEqual(final_evt["type"], "oled_update")
        self.assertEqual(final_evt["payload"]["current"], "amused")
        self.assertEqual(self.robot.oled.current_expression, "amused")


if __name__ == "__main__":
    unittest.main()
