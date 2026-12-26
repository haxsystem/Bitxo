"""Pruebas del motor de audio u-law/SFX/TTS y del controlador RGB del lomo."""

from __future__ import annotations

import tempfile
import unittest
import wave
from pathlib import Path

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
    BACKPACK_LIGHT_PRESETS,
    COZMO_AUDIO_FRAME_SAMPLES,
    SFX_DEFINITIONS,
    AudioUnavailableError,
    BackpackLightSpec,
    BitxoRobotClient,
    CliffSafetyGuardian,
    CozmoAudioEngine,
    OledExpressionEngine,
    SpatialGuardMap,
    build_custom_light_spec,
    encode_pcm16_to_mulaw_bytes,
    get_backpack_preset,
    load_wav_to_cozmo_frames,
    parse_hex_color,
    pcm16_to_cozmo_frames,
)


class _HwMockTransport:
    def __init__(self) -> None:
        self.connected = False
        self.volumes: list[int] = []
        self.audio_batches: list[list[bytes]] = []
        self.lights: list[BackpackLightSpec] = []

    def connect(self, on_telemetry, on_camera_frame=None) -> None:
        self.connected = True

    def disconnect(self) -> None:
        self.connected = False

    def drive_wheels(self, lwheel_speed: float, rwheel_speed: float, duration: float | None = None) -> None:
        pass

    def stop_all_motors(self) -> None:
        pass

    def set_head_angle(self, angle_rad: float) -> None:
        pass

    def set_lift_height(self, height_mm: float) -> None:
        pass

    def set_head_light(self, enable: bool) -> None:
        pass

    def enable_camera(self, enable: bool, color: bool = False) -> None:
        pass

    def display_frame(self, frame_128x32: np.ndarray) -> None:
        pass

    def play_audio(self, wav_path: str) -> None:
        self.play_audio_frames(load_wav_to_cozmo_frames(wav_path))

    def set_volume(self, level_u16: int) -> None:
        self.volumes.append(level_u16)

    def play_audio_frames(self, frames: list[bytes]) -> None:
        self.audio_batches.append(frames)

    def set_backpack_light(self, spec: BackpackLightSpec) -> None:
        self.lights.append(spec)


class TestAudioAndLights(unittest.TestCase):
    def test_mulaw_encoding_handles_full_int16_range_including_minus_32768(self) -> None:
        samples = np.array([-32768, -10000, -1000, 0, 1000, 10000, 32767], dtype=np.int16)
        encoded = encode_pcm16_to_mulaw_bytes(samples)
        self.assertEqual(len(encoded), len(samples))
        # Verifica coincidencia con pycozmo.audio y sin desbordamiento 256.
        self.assertEqual(list(encoded), [255, 228, 178, 1, 50, 100, 128])

        frames = pcm16_to_cozmo_frames(samples)
        self.assertEqual(len(frames), 1)
        self.assertEqual(len(frames[0]), COZMO_AUDIO_FRAME_SAMPLES)

    def test_all_sfx_synthesize_and_cache_valid_744_byte_frames(self) -> None:
        engine = CozmoAudioEngine()
        for code in SFX_DEFINITIONS:
            frames = engine.get_sfx_frames(code)
            self.assertGreaterEqual(len(frames), 4)
            for chunk in frames:
                self.assertEqual(len(chunk), COZMO_AUDIO_FRAME_SAMPLES)
            # Segunda llamada reutiliza el mismo caché en memoria.
            self.assertIs(engine.get_sfx_frames(code), frames)

        with self.assertRaises(KeyError):
            engine.get_sfx_frames("sonido_inexistente")

    def test_load_wav_resamples_48khz_stereo_to_cozmo_frames(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wav_path = Path(tmp) / "test_48k.wav"
            t = np.linspace(0.0, 0.1, 4800, endpoint=False)
            mono = (np.sin(2 * np.pi * 440.0 * t) * 16000).astype(np.int16)
            stereo = np.column_stack([mono, mono]).ravel()
            with wave.open(str(wav_path), "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(48000)
                wf.writeframes(stereo.tobytes())

            frames = load_wav_to_cozmo_frames(wav_path)
            self.assertGreaterEqual(len(frames), 3)
            self.assertEqual(len(frames[0]), COZMO_AUDIO_FRAME_SAMPLES)

    def test_tts_raises_explicit_error_when_piper_model_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            engine = CozmoAudioEngine(models_dir=tmp)
            self.assertFalse(engine.is_piper_available("es_MX-claude-high"))
            with self.assertRaises(AudioUnavailableError):
                engine.synthesize_tts_frames("Hola Bitxo", voice="es_MX-claude-high")

    def test_backpack_light_presets_and_hex_color(self) -> None:
        self.assertIn("calm_cyan", BACKPACK_LIGHT_PRESETS)
        calm = get_backpack_preset("calm_cyan")
        self.assertTrue(calm.is_pulsing)
        self.assertNotEqual(calm.effective_off_rgb, calm.on_rgb)
        idle = get_backpack_preset("idle_blue")
        self.assertFalse(idle.is_pulsing)
        self.assertEqual(idle.effective_off_rgb, idle.on_rgb)
        self.assertEqual(parse_hex_color("#ff8000"), (255, 128, 0))
        custom = build_custom_light_spec(10, 200, 120, pulse=True)
        self.assertTrue(custom.is_pulsing)
        self.assertEqual(custom.hex_color, "#0ac878")

    def test_robot_client_applies_audio_and_backpack_lights(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "hw.db")
            db.initialize()
            settings = SettingsRepository(db)
            transport = _HwMockTransport()
            client = BitxoRobotClient(
                transport=transport,
                guardian=CliffSafetyGuardian(
                    settings=settings,
                    surface_profiles=SurfaceProfileRepository(db),
                    spatial_map=SpatialGuardMap(
                        cell_size_mm=25.0,
                        cliff_margin_mm=45.0,
                        sensor_front_offset_mm=32.0,
                        repository=SpatialMapRepository(db),
                    ),
                ),
                oled=OledExpressionEngine(OledExpressionRepository(db)),
                settings=settings,
                logs=InteractionLogRepository(db),
                translator=Translator("es-419", strict=True),
            )
            client.connect()
            # Aplica volumen y luz RGB iniciales al conectar.
            self.assertEqual(len(transport.volumes), 1)
            self.assertEqual(len(transport.lights), 1)

            client.set_audio_volume(80)
            self.assertEqual(settings.get_int("audio.volume"), 80)
            self.assertEqual(transport.volumes[-1], int(round(0.8 * 65535)))

            client.set_audio_mode("silent")
            self.assertFalse(client.play_sfx("happy_chirp", force=False))
            self.assertTrue(client.play_sfx("happy_chirp", force=True))
            self.assertEqual(len(transport.audio_batches), 1)

            spec = client.set_backpack_preset("ironic_purple")
            self.assertEqual(spec.code, "ironic_purple")
            self.assertEqual(transport.lights[-1].code, "ironic_purple")
            client.disconnect()


if __name__ == "__main__":
    unittest.main()
