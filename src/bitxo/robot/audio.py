"""Motor de audio bajo demanda para Anki Cozmo 1.0 (u-law 22.050 Hz, SFX NumPy y Piper TTS)."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np

COZMO_SAMPLE_RATE = 22050
COZMO_AUDIO_FRAME_SAMPLES = 744
COZMO_AUDIO_FRAME_PERIOD_S = COZMO_AUDIO_FRAME_SAMPLES / COZMO_SAMPLE_RATE
MULAW_MAX = 0x7FFF
MULAW_BIAS = 132
SILENCE_MULAW_BYTE = 1


class AudioUnavailableError(RuntimeError):
    """Error explícito cuando un motor o dispositivo de audio no está disponible."""


@dataclass(frozen=True)
class SfxDefinition:
    """Metadatos de un efecto sonoro procedimental reproducible en Cozmo."""

    code: str
    i18n_name_key: str
    duration_s: float


SFX_DEFINITIONS: dict[str, SfxDefinition] = {
    "happy_chirp": SfxDefinition("happy_chirp", "audio.sfx.happy_chirp", 0.36),
    "ironic_sigh": SfxDefinition("ironic_sigh", "audio.sfx.ironic_sigh", 0.48),
    "curious_beep": SfxDefinition("curious_beep", "audio.sfx.curious_beep", 0.30),
    "breath_inhale": SfxDefinition("breath_inhale", "audio.sfx.breath_inhale", 0.64),
    "breath_exhale": SfxDefinition("breath_exhale", "audio.sfx.breath_exhale", 0.74),
    "high_five": SfxDefinition("high_five", "audio.sfx.high_five", 0.42),
    "alert_soft": SfxDefinition("alert_soft", "audio.sfx.alert_soft", 0.28),
}


def encode_pcm16_to_mulaw_bytes(samples_int16: np.ndarray) -> bytes:
    """Codifica un vector PCM int16 mono al formato u-law exacto de PyCozmo (vectorizado).

    Corrige además el desbordamiento de -32768 -> 256 presente en pycozmo 0.9.0.
    """
    arr = np.asarray(samples_int16, dtype=np.int32).ravel()
    if arr.size == 0:
        return b""

    # Evita -32768 que en pycozmo 0.9.0 producía 256 fuera de rango uint8.
    clipped = np.clip(arr, -32767, 32767)
    sign = np.where(clipped < 0, 0x80, 0).astype(np.int32)
    mag = np.minimum(np.abs(clipped) + MULAW_BIAS, MULAW_MAX)

    # Calcula la posición del bit más significativo entre 7 y 14 (idéntico a pycozmo.audio).
    position = np.full(mag.shape, 7, dtype=np.int32)
    for bit in range(8, 15):
        position = np.where(mag >= (1 << bit), bit, position)

    lsb = (mag >> (position - 4)) & 0x0F
    raw = sign | ((position - 7) << 4) | lsb
    # Equivalente exacto a -(~raw) en Python clampeado al rango válido [0..255].
    encoded = np.clip(raw + 1, 0, 255).astype(np.uint8)
    return encoded.tobytes()


def split_mulaw_into_frames(mulaw_bytes: bytes) -> list[bytes]:
    """Divide bytes u-law en paquetes exactos de 744 muestras exigidos por OutputAudio."""
    if not mulaw_bytes:
        return []
    frames: list[bytes] = []
    total = len(mulaw_bytes)
    step = COZMO_AUDIO_FRAME_SAMPLES
    for offset in range(0, total, step):
        chunk = mulaw_bytes[offset : offset + step]
        if len(chunk) < step:
            chunk = chunk + bytes([SILENCE_MULAW_BYTE]) * (step - len(chunk))
        frames.append(chunk)
    return frames


def pcm16_to_cozmo_frames(samples_int16: np.ndarray) -> list[bytes]:
    """Convierte PCM int16 mono 22.050 Hz directamente a lista de frames OutputAudio (744 B)."""
    return split_mulaw_into_frames(encode_pcm16_to_mulaw_bytes(samples_int16))


def load_wav_to_cozmo_frames(wav_path: str | Path) -> list[bytes]:
    """Carga un WAV PCM 16-bit (22.050 Hz o 48.000 Hz) y genera frames OutputAudio."""
    path = Path(wav_path)
    if not path.is_file():
        raise FileNotFoundError(f"Archivo de audio no encontrado: '{path}'")

    with wave.open(str(path), "rb") as wf:
        sampwidth = wf.getsampwidth()
        framerate = wf.getframerate()
        channels = wf.getnchannels()
        raw_pcm = wf.readframes(wf.getnframes())

    if sampwidth != 2:
        raise ValueError("Formato WAV inválido: solo se admite PCM de 16 bits.")

    samples = np.frombuffer(raw_pcm, dtype=np.int16)
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1).astype(np.int16)

    if framerate != COZMO_SAMPLE_RATE:
        # Remuestreo lineal liviano en NumPy (compatible con 16 kHz / 22.05 kHz / 44.1 kHz / 48 kHz).
        target_len = max(1, int(round(samples.size * (COZMO_SAMPLE_RATE / float(framerate)))))
        src_x = np.linspace(0.0, 1.0, num=samples.size, endpoint=False)
        dst_x = np.linspace(0.0, 1.0, num=target_len, endpoint=False)
        samples = np.interp(dst_x, src_x, samples.astype(np.float32)).astype(np.int16)

    return pcm16_to_cozmo_frames(samples)


def _tone_sweep(
    f_start: float,
    f_end: float,
    duration_s: float,
    *,
    amplitude: float = 0.55,
    harmonic: float = 0.18,
) -> np.ndarray:
    n = max(1, int(round(COZMO_SAMPLE_RATE * duration_s)))
    t = np.linspace(0.0, duration_s, num=n, endpoint=False, dtype=np.float64)
    freqs = np.linspace(f_start, f_end, num=n, dtype=np.float64)
    phase = 2.0 * np.pi * np.cumsum(freqs) / COZMO_SAMPLE_RATE
    wave_sig = np.sin(phase) + harmonic * np.sin(2.0 * phase)
    # Envolvente suave (fade-in / fade-out) para evitar clics en el parlante de Cozmo.
    env = np.ones(n, dtype=np.float64)
    fade = min(n // 5, int(COZMO_SAMPLE_RATE * 0.02))
    if fade > 1:
        env[:fade] = np.linspace(0.0, 1.0, fade)
        env[-fade:] = np.linspace(1.0, 0.0, fade)
    norm = np.max(np.abs(wave_sig)) or 1.0
    return (wave_sig / norm * env * amplitude * 28000.0).astype(np.int16)


def _silence(duration_s: float) -> np.ndarray:
    return np.zeros(max(1, int(round(COZMO_SAMPLE_RATE * duration_s))), dtype=np.int16)


def synthesize_sfx_pcm(effect_code: str) -> np.ndarray:
    """Sintetiza efectos robóticos expresivos en PCM int16 mono 22.050 Hz."""
    code = effect_code.strip().lower()
    if code == "happy_chirp":
        return np.concatenate(
            [
                _tone_sweep(680, 1180, 0.13, amplitude=0.62, harmonic=0.25),
                _silence(0.03),
                _tone_sweep(980, 1560, 0.18, amplitude=0.68, harmonic=0.20),
            ]
        )
    if code == "ironic_sigh":
        return np.concatenate(
            [
                _tone_sweep(560, 510, 0.12, amplitude=0.50, harmonic=0.10),
                _tone_sweep(510, 290, 0.34, amplitude=0.45, harmonic=0.08),
            ]
        )
    if code == "curious_beep":
        return np.concatenate(
            [
                _tone_sweep(620, 740, 0.11, amplitude=0.58, harmonic=0.20),
                _silence(0.04),
                _tone_sweep(760, 1120, 0.14, amplitude=0.62, harmonic=0.22),
            ]
        )
    if code == "breath_inhale":
        return _tone_sweep(310, 495, 0.62, amplitude=0.42, harmonic=0.12)
    if code == "breath_exhale":
        return _tone_sweep(480, 270, 0.72, amplitude=0.38, harmonic=0.10)
    if code == "high_five":
        return np.concatenate(
            [
                _tone_sweep(587, 587, 0.09, amplitude=0.60, harmonic=0.22),
                _silence(0.02),
                _tone_sweep(880, 880, 0.09, amplitude=0.64, harmonic=0.22),
                _silence(0.02),
                _tone_sweep(1175, 1320, 0.18, amplitude=0.70, harmonic=0.20),
            ]
        )
    if code == "alert_soft":
        return np.concatenate(
            [
                _tone_sweep(820, 680, 0.11, amplitude=0.58, harmonic=0.15),
                _silence(0.04),
                _tone_sweep(680, 520, 0.12, amplitude=0.58, harmonic=0.15),
            ]
        )
    raise KeyError(f"Efecto de sonido desconocido: '{effect_code}'")


class CozmoAudioEngine:
    """Gestiona caché de SFX procedimentales y síntesis opcional Piper TTS."""

    def __init__(self, *, models_dir: Path | str = "models/piper") -> None:
        self._models_dir = Path(models_dir)
        self._sfx_cache: dict[str, list[bytes]] = {}

    @staticmethod
    def list_sfx() -> list[SfxDefinition]:
        return list(SFX_DEFINITIONS.values())

    def get_sfx_frames(self, effect_code: str) -> list[bytes]:
        code = effect_code.strip().lower()
        if code not in SFX_DEFINITIONS:
            raise KeyError(f"Efecto de sonido desconocido: '{effect_code}'")
        cached = self._sfx_cache.get(code)
        if cached is not None:
            return cached
        pcm = synthesize_sfx_pcm(code)
        frames = pcm16_to_cozmo_frames(pcm)
        self._sfx_cache[code] = frames
        return frames

    def is_piper_available(self, voice: str) -> bool:
        binary = shutil.which("piper")
        model_file = self._models_dir / f"{voice}.onnx"
        return bool(binary) and model_file.is_file()

    def synthesize_tts_frames(self, text: str, *, voice: str) -> list[bytes]:
        """Sintetiza texto con Piper TTS local a frames OutputAudio (error explícito si no instalado)."""
        clean_text = text.strip()
        if not clean_text:
            raise ValueError("El texto para síntesis de voz no puede estar vacío.")
        binary = shutil.which("piper")
        if not binary:
            raise AudioUnavailableError(
                "Piper TTS no está instalado en el sistema (instala el extra 'audio' y descarga una voz)."
            )
        model_file = self._models_dir / f"{voice}.onnx"
        if not model_file.is_file():
            raise AudioUnavailableError(
                f"Modelo de voz Piper no encontrado en '{model_file}'."
            )
        with tempfile.TemporaryDirectory() as tmp:
            wav_out = Path(tmp) / "tts.wav"
            proc = subprocess.run(
                [binary, "--model", str(model_file), "--output_file", str(wav_out)],
                input=clean_text.encode("utf-8"),
                capture_output=True,
                timeout=15,
                check=False,
            )
            if proc.returncode != 0 or not wav_out.is_file():
                err = proc.stderr.decode("utf-8", errors="replace").strip()
                raise AudioUnavailableError(f"Error ejecutando Piper TTS: {err or proc.returncode}")
            return load_wav_to_cozmo_frames(wav_out)
