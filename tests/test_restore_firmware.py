from __future__ import annotations

import importlib.util
import json
import struct
import tempfile
import threading
import unittest
from pathlib import Path

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "restore_firmware.py"
_SPEC = importlib.util.spec_from_file_location("restore_firmware", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_MOD = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_MOD)


class _DummyPacket:
    def __init__(self, size: int) -> None:
        self._size = size

    def __len__(self) -> int:
        return self._size


class _DummyWindow:
    def __init__(self) -> None:
        self.expected_seq = 1
        self.next_seq = 3

    def acknowledge(self, seq: int) -> None:
        if seq >= self.expected_seq:
            self.expected_seq = seq + 1


class _DummySendThread:
    def __init__(self) -> None:
        self.window = _DummyWindow()
        self.lock = threading.Lock()
        self.last_ack = 0
        self.last_ack_time = 0.0
        self.frames: list[tuple[list[_DummyPacket], int, int, int]] = []

    def _send_frame(self, pkts: list[_DummyPacket], first_seq: int, seq: int, last_ack: int) -> None:
        self.frames.append((list(pkts), first_seq, seq, last_ack))


class RestoreFirmwareTest(unittest.TestCase):
    def test_decode_ota_status_signed_and_unsigned(self) -> None:
        self.assertEqual(_MOD.decode_ota_status(0), (0, "OKAY"))
        self.assertEqual(_MOD.decode_ota_status(5), (5, "NOT_ON_CHARGER"))
        self.assertEqual(_MOD.decode_ota_status(10), (10, "SUCCESS"))
        self.assertEqual(_MOD.decode_ota_status(248), (-8, "ERR_INCOMPATIBLE"))
        self.assertEqual(_MOD.decode_ota_status(252), (-4, "ERR_BAD_ENC"))
        self.assertEqual(_MOD.decode_ota_status(235), (-21, "ERR_ERASE_ERROR"))

    def test_compute_window_send_count_matches_anki_0x2000_window(self) -> None:
        # Al inicio (bytes_sent=0, bytes_acked=0, ventana=8192): exactamente 7 chunks (7168 B).
        self.assertEqual(_MOD.compute_window_send_count(382416, 0, 0, 8192, 1024), 7)
        # Cuando Cozmo confirma 2048 B: caben 2 chunks adicionales.
        self.assertEqual(_MOD.compute_window_send_count(382416, 7168, 2048, 8192, 1024), 2)
        # Al final con bloque parcial (464 B): incluye el último chunk parcial.
        self.assertEqual(_MOD.compute_window_send_count(382416, 381952, 380000, 8192, 1024), 1)
        # Cuando ya se envió todo: 0.
        self.assertEqual(_MOD.compute_window_send_count(382416, 382416, 380000, 8192, 1024), 0)

    def test_patch_send_packets_uses_prev_seq_for_large_bursts(self) -> None:
        st = _DummySendThread()
        _MOD.patch_pycozmo_send_thread(st, max_frame_payload_size=1037)
        pkts = [(10, _DummyPacket(1026)), (11, _DummyPacket(1026)), (12, _DummyPacket(1026))]
        st._send_packets(pkts, last_ack=7)
        self.assertEqual(len(st.frames), 3)
        self.assertEqual([(len(f[0]), f[1], f[2], f[3]) for f in st.frames], [
            (1, 10, 10, 7),
            (1, 11, 11, 7),
            (1, 12, 12, 7),
        ])

    def test_verify_safe_file_extracts_czm0_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            safe = Path(tmp) / "cozmo.safe"
            header = json.dumps({
                "version": 1299,
                "wifiSig": "a",
                "rtipSig": "b",
                "bodySig": "c",
            }).encode("utf-8").ljust(1024, b"\0")
            pad = b"\xff" * 1024
            czm = b"\xfc\xff\xff\xff\x11\x22\x33\x44CZM0" + struct.pack("<I", 1)
            safe.write_bytes(header + pad + czm)
            sig = _MOD.verify_safe_file(safe)
            self.assertEqual(sig["version"], 1299)
            self.assertEqual(sig["_czm0_version"], 1)

    def test_restore_script_advances_send_window_past_connect_seq_1(self) -> None:
        source = _SCRIPT_PATH.read_text(encoding="utf-8")
        self.assertIn("if st.window.next_seq == 0:", source)
        self.assertIn("st.window.expected_seq = 1", source)
        self.assertIn("st.window.next_seq = 1", source)

    def test_restore_script_includes_tolerant_frame_decoder_patch(self) -> None:
        source = _SCRIPT_PATH.read_text(encoding="utf-8")
        self.assertIn("def patch_pycozmo_frame_decoder(", source)
        self.assertIn("patch_pycozmo_frame_decoder(pycozmo.frame)", source)


if __name__ == "__main__":
    unittest.main()
