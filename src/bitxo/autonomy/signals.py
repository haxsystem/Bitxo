"""Detectores de señales físicas sin panel web: botón lomo, gestos cámara NumPy y brazo."""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

import numpy as np


@dataclass(frozen=True)
class SignalEvent:
    """Evento físico confirmado proveniente del robot o de la cámara local."""

    signal_code: str  # 'button_1tap' | 'button_2tap' | 'button_3tap' | 'button_long' | 'camera_cover' | 'camera_wave' | 'lift_touch'
    source: str  # 'button' | 'camera' | 'lift'
    detail: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "signal_code": self.signal_code,
            "source": self.source,
            "detail": dict(self.detail),
        }


class ButtonSignalDetector:
    """Decodifica toques simples, dobles, triples y pulsación larga en el botón del lomo."""

    def __init__(
        self,
        *,
        multi_tap_window_s: float = 0.65,
        long_press_s: float = 1.2,
    ) -> None:
        self._lock = threading.RLock()
        self._multi_tap_window_s = max(0.25, float(multi_tap_window_s))
        self._long_press_s = max(0.6, float(long_press_s))
        self._pressed = False
        self._press_started_mono: float | None = None
        self._long_emitted_for_hold = False
        self._tap_count = 0
        self._last_release_mono: float | None = None

    def on_button(self, pressed: bool, *, now: float | None = None) -> SignalEvent | None:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            if pressed and not self._pressed:
                self._pressed = True
                self._press_started_mono = ts
                self._long_emitted_for_hold = False
                return None

            if not pressed and self._pressed:
                self._pressed = False
                held_s = (ts - self._press_started_mono) if self._press_started_mono is not None else 0.0
                self._press_started_mono = None
                if self._long_emitted_for_hold:
                    self._long_emitted_for_hold = False
                    return None
                if held_s >= self._long_press_s:
                    self._tap_count = 0
                    self._last_release_mono = None
                    return SignalEvent(
                        signal_code="button_long",
                        source="button",
                        detail={"held_s": round(held_s, 2)},
                    )
                self._tap_count = min(3, self._tap_count + 1)
                self._last_release_mono = ts
                if self._tap_count >= 3:
                    count = self._tap_count
                    self._tap_count = 0
                    self._last_release_mono = None
                    return SignalEvent(
                        signal_code="button_3tap",
                        source="button",
                        detail={"taps": count},
                    )
            return None

    def poll(self, *, now: float | None = None) -> SignalEvent | None:
        """Emite pulsación larga en vivo o cierra la ventana de toques múltiples."""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            if (
                self._pressed
                and not self._long_emitted_for_hold
                and self._press_started_mono is not None
                and (ts - self._press_started_mono) >= self._long_press_s
            ):
                self._long_emitted_for_hold = True
                self._tap_count = 0
                self._last_release_mono = None
                return SignalEvent(
                    signal_code="button_long",
                    source="button",
                    detail={"held_s": round(ts - self._press_started_mono, 2)},
                )

            if (
                not self._pressed
                and self._tap_count > 0
                and self._last_release_mono is not None
                and (ts - self._last_release_mono) >= self._multi_tap_window_s
            ):
                count = self._tap_count
                self._tap_count = 0
                self._last_release_mono = None
                code = "button_1tap" if count == 1 else ("button_2tap" if count == 2 else "button_3tap")
                return SignalEvent(
                    signal_code=code,
                    source="button",
                    detail={"taps": count},
                )
            return None


class VisualSignalDetector:
    """Detecta gestos de mano claros en cámara 60x80 con NumPy puro (<0,5 ms en Pi 3B).

    - camera_cover: palma cubriendo la cámara ~1 s (caída brusca de brillo -> Modo Foco).
    - camera_wave: saludo lateral alternante izquierda <-> derecha (3+ cambios en 2,2 s -> Juego).
    """

    def __init__(
        self,
        *,
        cover_brightness_max: float = 24.0,
        ambient_min_brightness: float = 42.0,
        cover_hold_s: float = 0.9,
        cover_cooldown_s: float = 6.0,
        wave_motion_min: float = 9.0,
        wave_window_s: float = 2.2,
        wave_cooldown_s: float = 8.0,
    ) -> None:
        self._lock = threading.RLock()
        self._cover_brightness_max = float(cover_brightness_max)
        self._ambient_min_brightness = float(ambient_min_brightness)
        self._cover_hold_s = max(0.4, float(cover_hold_s))
        self._cover_cooldown_s = max(2.0, float(cover_cooldown_s))
        self._wave_motion_min = max(4.0, float(wave_motion_min))
        self._wave_window_s = max(1.0, float(wave_window_s))
        self._wave_cooldown_s = max(2.0, float(wave_cooldown_s))

        self._ambient_brightness: float | None = None
        self._cover_started_mono: float | None = None
        self._last_cover_emit_mono: float = -100.0
        self._last_wave_emit_mono: float = -100.0
        self._bg_frame: np.ndarray | None = None
        self._last_robot_moving_mono: float = -100.0
        self._wave_sides: deque[tuple[float, str]] = deque(maxlen=12)

    def process_frame(
        self,
        gray_small: np.ndarray | None,
        *,
        brightness: float,
        robot_moving: bool = False,
        now: float | None = None,
    ) -> SignalEvent | None:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            b = float(brightness)
            if robot_moving:
                self._last_robot_moving_mono = ts
                self._cover_started_mono = None
                self._wave_sides.clear()
                if gray_small is not None and gray_small.size > 0:
                    self._bg_frame = np.asarray(gray_small, dtype=np.float32)
                return None

            if (ts - self._last_robot_moving_mono) < 0.85:
                if gray_small is not None and gray_small.size > 0:
                    self._bg_frame = np.asarray(gray_small, dtype=np.float32)
                return None

            # 1. Detector de palma cubriendo la cámara (camera_cover).
            if self._ambient_brightness is None:
                self._ambient_brightness = b
            elif b > self._cover_brightness_max + 8.0:
                self._ambient_brightness = 0.92 * self._ambient_brightness + 0.08 * b

            ambient_ok = self._ambient_brightness >= self._ambient_min_brightness
            if ambient_ok and b <= self._cover_brightness_max:
                if self._cover_started_mono is None:
                    self._cover_started_mono = ts
                elif (
                    (ts - self._cover_started_mono) >= (self._cover_hold_s + 0.45)
                    and (ts - self._last_cover_emit_mono) >= self._cover_cooldown_s
                ):
                    held = ts - self._cover_started_mono
                    self._cover_started_mono = None
                    self._last_cover_emit_mono = ts
                    self._wave_sides.clear()
                    return SignalEvent(
                        signal_code="camera_cover",
                        source="camera",
                        detail={"held_s": round(held, 2), "brightness": round(b, 1)},
                    )
            else:
                if self._cover_started_mono is not None:
                    held = ts - self._cover_started_mono
                    self._cover_started_mono = None
                    if (
                        held >= self._cover_hold_s
                        and b >= (self._cover_brightness_max + 10.0)
                        and (ts - self._last_cover_emit_mono) >= self._cover_cooldown_s
                    ):
                        self._last_cover_emit_mono = ts
                        self._wave_sides.clear()
                        return SignalEvent(
                            signal_code="camera_cover",
                            source="camera",
                            detail={"held_s": round(held, 2), "brightness": round(b, 1)},
                        )

            # 2. Detector de saludo lateral (camera_wave: alternancias rápidas left <-> right contra fondo EMA).
            if gray_small is not None and gray_small.ndim == 2 and gray_small.size > 0:
                curr = np.asarray(gray_small, dtype=np.float32)
                if self._bg_frame is not None and self._bg_frame.shape == curr.shape:
                    diff = np.abs(curr - self._bg_frame)
                    cols = curr.shape[1]
                    mid = cols // 2
                    left_score = float(diff[:, :mid].mean())
                    right_score = float(diff[:, mid:].mean())
                    peak = max(left_score, right_score)
                    if peak >= self._wave_motion_min and abs(left_score - right_score) >= 3.0:
                        side = "left" if left_score > right_score else "right"
                        cutoff = ts - self._wave_window_s
                        while self._wave_sides and self._wave_sides[0][0] < cutoff:
                            self._wave_sides.popleft()
                        if not self._wave_sides or self._wave_sides[-1][1] != side:
                            self._wave_sides.append((ts, side))
                            if (
                                len(self._wave_sides) >= 4
                                and (ts - self._last_wave_emit_mono) >= self._wave_cooldown_s
                            ):
                                transitions = len(self._wave_sides)
                                self._wave_sides.clear()
                                self._last_wave_emit_mono = ts
                                self._bg_frame = 0.90 * self._bg_frame + 0.10 * curr
                                return SignalEvent(
                                    signal_code="camera_wave",
                                    source="camera",
                                    detail={"alternations": transitions, "peak_motion": round(peak, 1)},
                                )
                    # Adapta lentamente el fondo para tolerar cambios de luz ambiente.
                    self._bg_frame = 0.92 * self._bg_frame + 0.08 * curr
                else:
                    self._bg_frame = curr
            return None


class LiftTouchDetector:
    """Detecta un toque físico suave sobre el brazo levantado durante 'Choca esos cinco'."""

    def __init__(self, *, deflection_mm: float = 5.5, settle_s: float = 0.85) -> None:
        self._lock = threading.RLock()
        self._deflection_mm = max(2.5, float(deflection_mm))
        self._settle_s = max(0.2, float(settle_s))
        self._armed_until_mono: float = 0.0
        self._settle_until_mono: float = 0.0
        self._baseline_mm: float | None = None
        self._triggered = threading.Event()

    @property
    def is_armed(self) -> bool:
        with self._lock:
            return time.monotonic() < self._armed_until_mono

    def arm(self, *, duration_s: float = 7.0, now: float | None = None) -> threading.Event:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._triggered.clear()
            self._baseline_mm = None
            self._settle_until_mono = ts + self._settle_s
            self._armed_until_mono = ts + max(1.5, float(duration_s))
            return self._triggered

    def disarm(self) -> None:
        with self._lock:
            self._armed_until_mono = 0.0
            self._baseline_mm = None

    def process_lift_height(
        self,
        lift_height_mm: float,
        *,
        now: float | None = None,
    ) -> SignalEvent | None:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            if ts >= self._armed_until_mono:
                return None
            if ts < self._settle_until_mono:
                return None
            if self._baseline_mm is None:
                self._baseline_mm = float(lift_height_mm)
                return None
            delta = abs(float(lift_height_mm) - self._baseline_mm)
            if delta >= self._deflection_mm:
                self._armed_until_mono = 0.0
                self._baseline_mm = None
                self._triggered.set()
                return SignalEvent(
                    signal_code="lift_touch",
                    source="lift",
                    detail={"delta_mm": round(delta, 1)},
                )
            return None
