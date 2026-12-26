"""Pruebas del guardián anticaídas de 4 capas y del mapa espacial 2D."""

from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from bitxo.db import (
    Database,
    SettingsRepository,
    SpatialMapRepository,
    SurfaceProfileRepository,
)
from bitxo.robot import (
    CliffSafetyGuardian,
    Pose2D,
    ReflexActionType,
    RobotStatusFlag,
    RobotTelemetry,
    SafetyVerdict,
    SpatialGuardMap,
    extract_cliff_value,
    telemetry_from_pycozmo_packet,
)


def _telemetry(
    *,
    x_mm: float = 0.0,
    y_mm: float = 0.0,
    angle_rad: float = 0.0,
    cliff_raw: float = 320.0,
    lwheel: float = 0.0,
    rwheel: float = 0.0,
    accel_z: float = 9800.0,
    status_flags: int = 0,
) -> RobotTelemetry:
    return RobotTelemetry(
        timestamp_ms=1000,
        pose=Pose2D(x_mm=x_mm, y_mm=y_mm, angle_rad=angle_rad),
        battery_voltage=3.95,
        cliff_raw=cliff_raw,
        head_angle_rad=0.0,
        lift_height_mm=32.0,
        lwheel_speed_mmps=lwheel,
        rwheel_speed_mmps=rwheel,
        accel_x=0.0,
        accel_y=0.0,
        accel_z=accel_z,
        gyro_x=0.0,
        gyro_y=0.0,
        gyro_z=0.0,
        status_flags=status_flags,
    )


class TestSafetyAndMap(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "safety.db")
        self.db.initialize()
        self.settings = SettingsRepository(self.db)
        self.profiles = SurfaceProfileRepository(self.db)
        self.spatial_repo = SpatialMapRepository(self.db)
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

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_uncalibrated_surface_blocks_driving(self) -> None:
        result = self.guardian.validate_drive_command(
            lwheel_speed_mmps=30.0, rwheel_speed_mmps=30.0, duration_s=0.5
        )
        self.assertEqual(result.verdict, SafetyVerdict.BLOCKED)
        self.assertEqual(result.reason_key, "safety.not_calibrated")

    def test_dark_or_glass_surface_fails_calibration_explicitly(self) -> None:
        low_ir_samples = [60.0 + (i % 4) for i in range(25)]
        outcome = self.guardian.calibrate_surface("mesa_negra", low_ir_samples)
        self.assertFalse(outcome.usable)
        self.assertEqual(outcome.reason_key, "safety.calibration.low_contrast")

        drive = self.guardian.validate_drive_command(
            lwheel_speed_mmps=25.0, rwheel_speed_mmps=25.0, duration_s=0.5
        )
        self.assertEqual(drive.verdict, SafetyVerdict.BLOCKED)

    def test_valid_calibration_clamps_speed_and_allows_safe_forward(self) -> None:
        samples = [340.0 + (i % 5) for i in range(30)]
        outcome = self.guardian.calibrate_surface("escritorio_madera", samples)
        self.assertTrue(outcome.usable)

        drive = self.guardian.validate_drive_command(
            lwheel_speed_mmps=120.0, rwheel_speed_mmps=120.0, duration_s=0.5
        )
        self.assertEqual(drive.verdict, SafetyVerdict.CLAMPED_ALLOW)
        self.assertEqual(drive.lwheel_speed_mmps, 45.0)
        self.assertEqual(drive.rwheel_speed_mmps, 45.0)

    def test_cliff_detection_latches_emergency_and_builds_geofence(self) -> None:
        self.guardian.calibrate_surface("escritorio", [350.0] * 25)
        # Avance seguro inicial registrando camino visitado.
        for x in (0.0, 25.0, 50.0, 75.0, 100.0):
            self.guardian.process_telemetry(_telemetry(x_mm=x, cliff_raw=345.0))

        # Caída súbita de reflexión IR (abismo en x ~ 132 mm; vacío real lee ~10..45).
        directive = self.guardian.process_telemetry(_telemetry(x_mm=100.0, cliff_raw=25.0))
        self.assertEqual(directive.action, ReflexActionType.STOP_AND_RETREAT)
        self.assertTrue(self.guardian.emergency_latched)
        self.assertIsNotNone(directive.cliff_pose)

        # Mientras dure emergencia no permite avanzar, pero SÍ permite girar en el sitio para alejarse.
        blocked = self.guardian.validate_drive_command(
            lwheel_speed_mmps=30.0, rwheel_speed_mmps=30.0, duration_s=0.5, pose=Pose2D(x_mm=50.0)
        )
        self.assertEqual(blocked.verdict, SafetyVerdict.BLOCKED)
        self.assertEqual(blocked.reason_key, "safety.emergency_active")

        turn_away = self.guardian.validate_drive_command(
            lwheel_speed_mmps=-35.0, rwheel_speed_mmps=35.0, duration_s=0.35, pose=Pose2D(x_mm=50.0)
        )
        self.assertEqual(turn_away.verdict, SafetyVerdict.ALLOW)

        # Tras 10 lecturas estables sobre superficie sólida (>1.15 * umbral), auto-libera emergencia
        # manteniendo el borde y la geocerca de 70 mm activos.
        for _ in range(10):
            self.guardian.process_telemetry(_telemetry(x_mm=50.0, cliff_raw=345.0))
        self.assertFalse(self.guardian.emergency_latched)

        # La geocerca sigue impidiendo avanzar hacia el borde en x~132.
        near_edge = self.guardian.validate_drive_command(
            lwheel_speed_mmps=30.0, rwheel_speed_mmps=30.0, duration_s=1.0, pose=Pose2D(x_mm=70.0)
        )
        self.assertEqual(near_edge.verdict, SafetyVerdict.BLOCKED)
        self.assertEqual(near_edge.reason_key, "safety.geofence_blocked")

        # Pero si gira 180° para ALEJARSE del abismo (incluso estando cerca del margen), SÍ lo permite.
        escape_away = self.guardian.validate_drive_command(
            lwheel_speed_mmps=30.0,
            rwheel_speed_mmps=30.0,
            duration_s=1.0,
            pose=Pose2D(x_mm=95.0, y_mm=0.0, angle_rad=math.pi),
        )
        self.assertEqual(escape_away.verdict, SafetyVerdict.ALLOW)

    def test_put_down_after_pickup_clears_stale_odometry_map(self) -> None:
        self.guardian.calibrate_surface("escritorio", [865.0] * 25)
        self.guardian.process_telemetry(_telemetry(x_mm=80.0, cliff_raw=80.0))
        self.assertEqual(self.spatial_map.snapshot()["counts"]["cliff"], 1)

        # Levantar y volver a apoyar reinicia celdas viejas conservando el perfil IR.
        self.guardian.process_telemetry(_telemetry(status_flags=int(RobotStatusFlag.IS_PICKED_UP)))
        # Mientras sigue en el aire (IS_PICKED_UP parpadea pero IS_CLIFF_DETECTED sigue activo),
        # NO debe disparar un falso abismo ni desbloquear el estado levantado.
        mid_air = self.guardian.process_telemetry(
            _telemetry(
                x_mm=0.0,
                cliff_raw=210.0,
                status_flags=int(RobotStatusFlag.IS_CLIFF_DETECTED),
            )
        )
        self.assertEqual(mid_air.action, ReflexActionType.NONE)
        self.assertTrue(self.guardian.is_picked_up)

        self.guardian.process_telemetry(_telemetry(x_mm=0.0, cliff_raw=860.0, status_flags=0))
        self.assertFalse(self.guardian.is_picked_up)
        self.assertFalse(self.guardian.emergency_latched)
        self.assertIsNotNone(self.guardian.active_profile)
        self.assertEqual(self.spatial_map.snapshot()["counts"]["cliff"], 0)

    def test_mid_air_cliff_flicker_after_pickup_never_latches_emergency(self) -> None:
        self.guardian.calibrate_surface("escritorio", [865.0] * 25)
        self.guardian.process_telemetry(_telemetry(status_flags=int(RobotStatusFlag.IS_PICKED_UP)))
        flicker = self.guardian.process_telemetry(
            _telemetry(cliff_raw=210.0, status_flags=int(RobotStatusFlag.IS_CLIFF_DETECTED))
        )
        self.assertEqual(flicker.action, ReflexActionType.NONE)
        self.assertTrue(self.guardian.is_picked_up)
        self.assertFalse(self.guardian.emergency_latched)

    def test_blind_reverse_blocked_but_validated_reverse_allowed(self) -> None:
        self.guardian.calibrate_surface("escritorio", [350.0] * 25)

        # En x=0 sin haber recorrido x<0, retroceder a ciegas debe bloquearse.
        blind = self.guardian.validate_drive_command(
            lwheel_speed_mmps=-30.0, rwheel_speed_mmps=-30.0, duration_s=1.0, pose=Pose2D(x_mm=0.0)
        )
        self.assertEqual(blind.verdict, SafetyVerdict.BLOCKED)
        self.assertEqual(blind.reason_key, "safety.reverse_blind_blocked")

        # Si ya recorrió y validó x=0..60 como seguro, retroceder de 60 a 30 sí es seguro.
        for x in (0.0, 20.0, 40.0, 60.0):
            self.guardian.process_telemetry(_telemetry(x_mm=x, cliff_raw=350.0))

        safe_rev = self.guardian.validate_drive_command(
            lwheel_speed_mmps=-30.0, rwheel_speed_mmps=-30.0, duration_s=1.0, pose=Pose2D(x_mm=60.0)
        )
        self.assertEqual(safe_rev.verdict, SafetyVerdict.ALLOW)

    def test_picked_up_stops_and_blocks_drive(self) -> None:
        self.guardian.calibrate_surface("escritorio", [350.0] * 25)

        # Inclinar la cabeza reduce accel_z por geometría sin levantar el robot: NO debe disparar.
        tilted_head = self.guardian.process_telemetry(_telemetry(accel_z=5200.0, status_flags=0))
        self.assertEqual(tilted_head.action, ReflexActionType.NONE)

        # Flag real de firmware IS_PICKED_UP dispara SOLO en flanco ascendente (1 vez, sin spam a 33 Hz).
        directive = self.guardian.process_telemetry(
            _telemetry(status_flags=int(RobotStatusFlag.IS_PICKED_UP))
        )
        self.assertEqual(directive.action, ReflexActionType.STOP_PICKED_UP)

        repeated = self.guardian.process_telemetry(
            _telemetry(status_flags=int(RobotStatusFlag.IS_PICKED_UP))
        )
        self.assertEqual(repeated.action, ReflexActionType.NONE)

        drive = self.guardian.validate_drive_command(
            lwheel_speed_mmps=20.0, rwheel_speed_mmps=20.0, duration_s=0.5
        )
        self.assertEqual(drive.verdict, SafetyVerdict.BLOCKED)
        self.assertEqual(drive.reason_key, "safety.picked_up")

    def test_cliff_reflex_fires_once_per_emergency_latch(self) -> None:
        self.guardian.calibrate_surface("escritorio", [865.0] * 25)
        # Parche negro de mousepad (~235 en mesa de 865) NO debe disparar falso abismo.
        dark_mat = self.guardian.process_telemetry(_telemetry(x_mm=40.0, cliff_raw=235.0))
        self.assertEqual(dark_mat.action, ReflexActionType.NONE)

        first = self.guardian.process_telemetry(_telemetry(x_mm=50.0, cliff_raw=30.0))
        second = self.guardian.process_telemetry(_telemetry(x_mm=50.0, cliff_raw=20.0))
        self.assertEqual(first.action, ReflexActionType.STOP_AND_RETREAT)
        self.assertEqual(second.action, ReflexActionType.NONE)

    def test_cozmo_1_0_single_active_cliff_channel_and_real_status_flags(self) -> None:
        # Paquete real capturado de Cozmo 1.0 (HW v4): canal 0 activo = 865, canales 1..3 = 0.
        self.assertEqual(extract_cliff_value([865, 0, 0, 0], active_channels=(0,)), 865.0)

        class _FakePacket:
            timestamp = 42
            pose_x = 1.0
            pose_y = 2.0
            pose_angle_rad = 0.0
            battery_voltage = 4.02
            cliff_data_raw = [865, 0, 0, 0]
            head_angle_rad = -0.4
            lift_height_mm = 32.0
            lwheel_speed_mmps = 0.0
            rwheel_speed_mmps = 0.0
            accel_x = 0.0
            accel_y = 0.0
            accel_z = 8700.0
            gyro_x = 0.0
            gyro_y = 0.0
            gyro_z = 0.0
            status = 0x3311

        tel = telemetry_from_pycozmo_packet(_FakePacket(), active_cliff_channels=(0,))
        self.assertEqual(tel.cliff_raw, 865.0)
        self.assertEqual(tel.cliff_channels, (865.0, 0.0, 0.0, 0.0))
        self.assertTrue(tel.is_on_charger)
        self.assertTrue(tel.is_charging)
        self.assertFalse(tel.is_picked_up_flag)
        self.assertFalse(tel.is_cliff_detected_flag)

    def test_firmware_cliff_flag_triggers_reflex_immediately(self) -> None:
        self.guardian.calibrate_surface("escritorio", [865.0] * 25)
        directive = self.guardian.process_telemetry(
            _telemetry(
                x_mm=20.0,
                cliff_raw=700.0,
                status_flags=int(RobotStatusFlag.IS_CLIFF_DETECTED),
            )
        )
        self.assertEqual(directive.action, ReflexActionType.STOP_AND_RETREAT)

    def test_frontier_triggers_visual_check_directive(self) -> None:
        self.guardian.calibrate_surface("escritorio", [350.0] * 25)
        directive = self.guardian.process_telemetry(
            _telemetry(x_mm=0.0, cliff_raw=350.0, lwheel=30.0, rwheel=30.0)
        )
        self.assertEqual(directive.action, ReflexActionType.REQUEST_VISUAL_CHECK)


if __name__ == "__main__":
    unittest.main()
