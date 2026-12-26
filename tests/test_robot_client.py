"""Pruebas de integración de BitxoRobotClient usando un doble de transporte determinista."""

from __future__ import annotations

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
    PyCozmoTransport,
    RobotTelemetry,
    SafetyVerdict,
    SpatialGuardMap,
    parse_cozmo_wifi_outputs,
)


class _DeterministicMockTransport:
    """Doble de transporte solo para pruebas automatizadas (sin acceso a hardware real)."""

    def __init__(self) -> None:
        self.connected = False
        self.stop_calls = 0
        self.drive_calls: list[tuple[float, float, float | None]] = []
        self.frames: list[np.ndarray] = []
        self._on_telemetry: Callable[[RobotTelemetry], None] | None = None

    def connect(
        self,
        on_telemetry: Callable[[RobotTelemetry], None],
        on_camera_frame: Callable[[Any], None] | None = None,
    ) -> None:
        self.connected = True
        self._on_telemetry = on_telemetry

    def disconnect(self) -> None:
        self.connected = False

    def emit(self, telemetry: RobotTelemetry) -> None:
        assert self._on_telemetry is not None
        self._on_telemetry(telemetry)

    def drive_wheels(
        self, lwheel_speed: float, rwheel_speed: float, duration: float | None = None
    ) -> None:
        self.drive_calls.append((lwheel_speed, rwheel_speed, duration))

    def stop_all_motors(self) -> None:
        self.stop_calls += 1

    def set_head_angle(self, angle_rad: float) -> None:
        pass

    def set_lift_height(self, height_mm: float) -> None:
        pass

    def set_head_light(self, enable: bool) -> None:
        pass

    def enable_camera(self, enable: bool, color: bool = False) -> None:
        pass

    def display_frame(self, frame_128x32: np.ndarray) -> None:
        self.frames.append(frame_128x32)

    def play_audio(self, wav_path: str) -> None:
        pass

    def set_volume(self, level_u16: int) -> None:
        pass

    def play_audio_frames(self, frames: list[bytes]) -> None:
        pass

    def set_backpack_light(self, spec: Any) -> None:
        pass


def _make_telemetry(x_mm: float, cliff_raw: float, voltage: float = 3.92) -> RobotTelemetry:
    return RobotTelemetry(
        timestamp_ms=100,
        pose=Pose2D(x_mm=x_mm, y_mm=0.0, angle_rad=0.0),
        battery_voltage=voltage,
        cliff_raw=cliff_raw,
        head_angle_rad=0.0,
        lift_height_mm=32.0,
        lwheel_speed_mmps=0.0,
        rwheel_speed_mmps=0.0,
        accel_x=0.0,
        accel_y=0.0,
        accel_z=9800.0,
        gyro_x=0.0,
        gyro_y=0.0,
        gyro_z=0.0,
    )


class TestBitxoRobotClient(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "client.db")
        self.db.initialize()
        self.settings = SettingsRepository(self.db)
        self.profiles = SurfaceProfileRepository(self.db)
        self.spatial_repo = SpatialMapRepository(self.db)
        self.logs = InteractionLogRepository(self.db)
        self.oled = OledExpressionEngine(OledExpressionRepository(self.db))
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
        self.transport = _DeterministicMockTransport()
        self.client = BitxoRobotClient(
            transport=self.transport,
            guardian=self.guardian,
            oled=self.oled,
            settings=self.settings,
            logs=self.logs,
            translator=Translator("es-419", strict=True),
        )

    def tearDown(self) -> None:
        self.client.disconnect()
        self._tmp.cleanup()

    def test_end_to_end_cliff_reflex_stops_retreats_straight_and_logs(self) -> None:
        self.client.connect()
        self.assertTrue(self.client.connected)
        self.assertEqual(self.oled.current_expression, "neutral")

        # Calibración previa sobre mesa válida.
        cal = self.guardian.calibrate_surface("escritorio_test", [340.0] * 25)
        self.assertTrue(cal.usable)

        # Telemetría inicial estable y evaluación de batería.
        self.transport.emit(_make_telemetry(x_mm=0.0, cliff_raw=340.0, voltage=3.92))
        battery = self.client.assess_current_battery()
        self.assertEqual(battery.status, "good")

        # Conducción segura autorizada.
        drive_ok = self.client.safe_drive(35.0, 35.0, duration_s=0.5)
        self.assertTrue(drive_ok.executed)
        self.assertEqual(drive_ok.validation.verdict, SafetyVerdict.ALLOW)

        # Simula detección brusca de borde en x=80 mm (vacío real en Cozmo lee ~10..45).
        stops_before = self.transport.stop_calls
        self.transport.emit(_make_telemetry(x_mm=80.0, cliff_raw=25.0))
        self.assertTrue(self.client.wait_for_reflex_idle(timeout_s=2.0))

        self.assertGreater(self.transport.stop_calls, stops_before)
        self.assertEqual(self.oled.current_expression, "cliff_panic")

        # El último comando a orugas debe ser un retroceso recto (ambas ruedas negativas e iguales).
        last_l, last_r, last_dur = self.transport.drive_calls[-1]
        self.assertLess(last_l, 0.0)
        self.assertEqual(last_l, last_r)
        self.assertGreater(last_dur or 0.0, 0.0)

        # Queda persistido el evento en bitácora y la celda cliff en SQLite.
        recent_logs = self.logs.recent(limit=5)
        self.assertTrue(any(item["event_type"] == "cliff_reflex" for item in recent_logs))
        cells = self.spatial_repo.load_for_profile(cal.profile.id)
        self.assertTrue(any(cell.state == "cliff" for cell in cells))

        # Limpiar emergencia y reintentar avanzar hacia el borde debe quedar bloqueado por geocerca.
        self.guardian.clear_emergency()
        self.transport.emit(_make_telemetry(x_mm=40.0, cliff_raw=340.0))
        blocked = self.client.safe_drive(35.0, 35.0, duration_s=1.0)
        self.assertFalse(blocked.executed)
        self.assertEqual(blocked.validation.verdict, SafetyVerdict.BLOCKED)
        self.assertEqual(blocked.validation.reason_key, "safety.geofence_blocked")

        # Reconectar una sesión nueva reinicia odometría (sin abismos fantasma) conservando perfil IR.
        self.client.disconnect()
        self.client.connect()
        self.assertIsNotNone(self.guardian.active_profile)
        self.assertEqual(self.spatial_map.snapshot()["counts"]["cliff"], 0)

    def test_battery_critical_assessment(self) -> None:
        self.client.connect()
        self.transport.emit(_make_telemetry(x_mm=0.0, cliff_raw=340.0, voltage=3.52))
        battery = self.client.assess_current_battery()
        self.assertEqual(battery.status, "critical")
        self.assertEqual(battery.i18n_key, "battery.status.critical")

    def test_pycozmo_mtu_and_seq_split_patch_prevents_fragmentation_and_off_by_one(self) -> None:
        frames_sent: list[tuple[list[bytes], int, int, int]] = []

        class _FakeSendThread:
            def _send_frame(self, pkts, first_seq, seq, last_ack):
                frames_sent.append((list(pkts), first_seq, seq, last_ack))

        class _FakeCli:
            class conn:
                send_thread = _FakeSendThread()

        cli = _FakeCli()
        PyCozmoTransport._apply_pycozmo_mtu_and_seq_fix(cli, safe_payload_limit=480)

        # 10 paquetes de 100 bytes cada uno (104 B con cabecera) -> debe partirse en 3 tramas < 480 B.
        batch = [(10 + i, b"x" * 100) for i in range(10)]
        cli.conn.send_thread._send_packets(batch, 99)

        self.assertEqual(len(frames_sent), 3)
        # Cada trama debe reportar exactamente [first_seq..last_seq] sin off-by-one.
        self.assertEqual((frames_sent[0][1], frames_sent[0][2], len(frames_sent[0][0])), (10, 13, 4))
        self.assertEqual((frames_sent[1][1], frames_sent[1][2], len(frames_sent[1][0])), (14, 17, 4))
        self.assertEqual((frames_sent[2][1], frames_sent[2][2], len(frames_sent[2][0])), (18, 19, 2))
        for pkts, _, _, ack in frames_sent:
            self.assertEqual(ack, 99)
            self.assertLess(sum(4 + len(p) for p in pkts), 480)

    def test_duplicate_ack_does_not_reset_last_ack_time_when_window_not_advancing(self) -> None:
        import threading

        class _FakeWindow:
            def __init__(self):
                self.expected_seq = 10
                self.next_seq = 13

            def acknowledge(self, seq):
                if seq >= self.expected_seq:
                    self.expected_seq = seq + 1

        class _FakeSendThread:
            def __init__(self):
                self.window = _FakeWindow()
                self.lock = threading.Lock()
                self.last_ack = 0
                self.last_ack_time = 100.0

            def _send_frame(self, pkts, first_seq, seq, last_ack):
                pass

        class _FakeCli:
            class conn:
                send_thread = _FakeSendThread()

        cli = _FakeCli()
        PyCozmoTransport._apply_pycozmo_protocol_fixes(cli)

        # ACK duplicado (seq=9 < expected_seq=10): NO debe resetear last_ack_time.
        cli.conn.send_thread.ack(9, 50)
        self.assertEqual(cli.conn.send_thread.last_ack_time, 100.0)
        self.assertEqual(cli.conn.send_thread.last_ack, 50)

        # ACK real (seq=10 avanza expected_seq -> 11): SÍ actualiza last_ack_time.
        cli.conn.send_thread.ack(10, 51)
        self.assertGreater(cli.conn.send_thread.last_ack_time, 100.0)

    def test_oob_ping_never_sends_after_disconnect(self) -> None:
        sent_pings: list[Any] = []

        class _FakeSendThread:
            def __init__(self):
                self.disconnected = False
                self.stop_flag = False
                self.outgoing_packets = 0

            def _send_frame(self, pkts, first_seq, seq, last_ack):
                pass

            def _send_ping(self, pkt):
                sent_pings.append(pkt)

        class _FakeConn:
            CONNECTED = 2

            def __init__(self):
                self.state = 2
                self.ping_counter = 0
                self.send_thread = _FakeSendThread()

            def _send_ping(self):
                pass

        class _FakeCli:
            def __init__(self):
                self.conn = _FakeConn()

        cli = _FakeCli()
        PyCozmoTransport._apply_pycozmo_protocol_fixes(cli)

        # Con disconnected=True, _oob_send_ping debe abortar sin emitir ningún paquete.
        cli.conn.send_thread.disconnected = True
        cli.conn._send_ping()
        self.assertEqual(len(sent_pings), 0)
        self.assertEqual(cli.conn.ping_counter, 0)

        # Con estado distinto de CONNECTED, también aborta.
        cli.conn.send_thread.disconnected = False
        cli.conn.state = 0
        cli.conn._send_ping()
        self.assertEqual(len(sent_pings), 0)

    def test_bounded_resend_caps_at_4_packets_and_uses_250ms_ack_timeout(self) -> None:
        import threading
        import time as _time

        class _FakeWindow:
            def __init__(self):
                self.expected_seq = 1
                self.next_seq = 13
                self.max_seq = 65536

            def acknowledge(self, seq):
                pass

            def get(self):
                return [(i, f"pkt-{i}") for i in range(1, 13)]

        class _FakeSendThread:
            ACK_TIMEOUT = 0.10

            def __init__(self):
                self.window = _FakeWindow()
                self.lock = threading.Lock()
                self.last_ack = 0
                self.last_ack_time = _time.perf_counter() - 0.30

            def _send_frame(self, pkts, first_seq, seq, last_ack):
                pass

        class _FakeCli:
            class conn:
                send_thread = _FakeSendThread()

        cli = _FakeCli()
        PyCozmoTransport._apply_pycozmo_protocol_fixes(cli)

        self.assertAlmostEqual(cli.conn.send_thread.ACK_TIMEOUT, 0.25, places=3)
        resent = cli.conn.send_thread._resend_messages()
        # Máximo 4 paquetes por ciclo de retransmisión para no saturar al ESP8266.
        self.assertEqual(len(resent), 4)
        self.assertEqual([seq for seq, _ in resent], [1, 2, 3, 4])

    def test_play_audio_frames_omits_display_image_and_aborts_on_congested_window(self) -> None:
        import threading

        sent_pkts: list[str] = []

        class _FakeProtocolEncoder:
            @staticmethod
            def OutputAudio(samples):
                return ("OutputAudio", len(samples))

            @staticmethod
            def OutputSilence():
                return ("OutputSilence", 0)

            @staticmethod
            def DisplayImage(image):
                return ("DisplayImage", len(image))

        class _FakePyCozmo:
            protocol_encoder = _FakeProtocolEncoder

        class _FakeWindow:
            def __init__(self, in_flight: int):
                self.expected_seq = 10
                self.next_seq = 10 + in_flight
                self.max_seq = 65536

        class _FakeSendThread:
            def __init__(self, in_flight: int):
                self.window = _FakeWindow(in_flight)
                self.lock = threading.Lock()

        class _FakeConn:
            def __init__(self, in_flight: int):
                self.send_thread = _FakeSendThread(in_flight)

            def send(self, pkt):
                sent_pkts.append(pkt[0])

        class _FakeCli:
            def __init__(self, in_flight: int):
                self.conn = _FakeConn(in_flight)

        transport = PyCozmoTransport()
        transport._pycozmo = _FakePyCozmo
        transport._last_rle_buf = b"\x01\x02\x03"

        # Ventana sana (in_flight=2): envía solo OutputAudio + OutputSilence final, CERO DisplayImage.
        transport._cli = _FakeCli(in_flight=2)
        transport.play_audio_frames([b"\x01" * 744, b"\x01" * 744])
        self.assertEqual(sent_pkts, ["OutputAudio", "OutputAudio", "OutputSilence"])

        # Ventana congestionada (in_flight=10 >= 6): aborta limpiamente sin inundar SendWindow.
        sent_pkts.clear()
        transport._cli = _FakeCli(in_flight=10)
        transport.play_audio_frames([b"\x01" * 744])
        self.assertEqual(sent_pkts, [])

    def test_parse_cozmo_wifi_outputs_detects_ready_associating_and_disconnected(self) -> None:
        ready = parse_cozmo_wifi_outputs(
            interface="wlan0",
            dev_status_out="eth0:connected:netplan-eth0\nwlan0:connected:bitxo-cozmo\n",
            ip_addr_out="inet 172.31.1.10/24 brd 172.31.1.255 scope global wlan0\n",
            wifi_list_out="*:Cozmo_44D354:78\n :CASA BAYRO:90\n",
        )
        self.assertEqual(ready.status, "ready")
        self.assertEqual(ready.ipv4, "172.31.1.10")
        self.assertEqual(ready.signal_pct, 78)
        self.assertEqual(ready.ssid, "Cozmo_44D354")

        assoc = parse_cozmo_wifi_outputs(
            interface="wlan0",
            dev_status_out="wlan0:connecting (configuring):bitxo-cozmo\n",
            ip_addr_out="",
        )
        self.assertEqual(assoc.status, "associating")

        disc = parse_cozmo_wifi_outputs(
            interface="wlan0",
            dev_status_out="wlan0:disconnected:--\n",
            ip_addr_out="",
        )
        self.assertEqual(disc.status, "disconnected")


if __name__ == "__main__":
    unittest.main()
