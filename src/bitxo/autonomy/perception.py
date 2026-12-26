"""Detector local de presencia y movimiento en escritorio con NumPy (<1 ms en Pi 3B)."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any

import numpy as np


@dataclass(frozen=True)
class PerceptionSnapshot:
    """Resumen instantáneo de percepción visual y actividad en escritorio."""

    presence_detected: bool
    motion_score: float
    noise_floor: float
    motion_zone: str
    lighting_level: str
    brightness: float
    desk_session_min: float
    absence_duration_s: float
    just_arrived: bool
    frames_analyzed: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "presence_detected": self.presence_detected,
            "motion_score": round(self.motion_score, 2),
            "noise_floor": round(self.noise_floor, 2),
            "motion_zone": self.motion_zone,
            "lighting_level": self.lighting_level,
            "brightness": round(self.brightness, 1),
            "desk_session_min": round(self.desk_session_min, 1),
            "absence_duration_s": round(self.absence_duration_s, 1),
            "just_arrived": self.just_arrived,
            "frames_analyzed": self.frames_analyzed,
        }


class PresenceMotionDetector:
    """Estima presencia humana, dirección de movimiento y fatiga continua de escritorio.

    Opera en NumPy puro sobre mini-frames 60x80 uint8 (~4,8 KB) descartando ego-movimiento
    cuando las orugas o cabeza de Cozmo están en movimiento.
    """

    def __init__(
        self,
        *,
        motion_threshold: float = 4.5,
        presence_hold_s: float = 90.0,
        absence_greet_s: float = 180.0,
        session_reset_absence_s: float = 300.0,
    ) -> None:
        self._lock = threading.RLock()
        self._motion_threshold = max(1.0, float(motion_threshold))
        self._presence_hold_s = max(10.0, float(presence_hold_s))
        self._absence_greet_s = max(30.0, float(absence_greet_s))
        self._session_reset_absence_s = max(60.0, float(session_reset_absence_s))

        self._prev_frame: np.ndarray | None = None
        self._noise_floor: float | None = None
        self._ema_motion: float = 0.0
        self._motion_zone: str = "none"
        self._brightness: float = 0.0
        self._frames_analyzed: int = 0

        self._last_activity_mono: float | None = None
        self._desk_session_start_mono: float | None = None
        self._pending_just_arrived: bool = False
        self._last_robot_moving_mono: float = 0.0

    def configure(
        self,
        *,
        motion_threshold: float | None = None,
        presence_hold_s: float | None = None,
        absence_greet_s: float | None = None,
    ) -> None:
        with self._lock:
            if motion_threshold is not None:
                self._motion_threshold = max(1.0, float(motion_threshold))
            if presence_hold_s is not None:
                self._presence_hold_s = max(10.0, float(presence_hold_s))
            if absence_greet_s is not None:
                self._absence_greet_s = max(30.0, float(absence_greet_s))

    @staticmethod
    def classify_lighting(brightness: float) -> str:
        if brightness < 35.0:
            return "dark"
        if brightness < 75.0:
            return "dim"
        if brightness <= 195.0:
            return "normal"
        return "bright"

    def record_user_activity(self, *, now: float | None = None) -> None:
        """Registra actividad humana explícita (p. ej. interacción en panel web o feedback)."""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._register_activity_locked(ts)

    def reset_desk_session(self, *, now: float | None = None) -> None:
        """Reinicia el contador de fatiga tras completar una pausa o feedback positivo."""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            if self._last_activity_mono is not None:
                self._desk_session_start_mono = ts

    def consume_just_arrived(self) -> bool:
        """Consume el evento único de llegada al escritorio."""
        with self._lock:
            val = self._pending_just_arrived
            self._pending_just_arrived = False
            return val

    def process_frame(
        self,
        gray_small: np.ndarray | None,
        *,
        brightness: float,
        robot_moving: bool = False,
        now: float | None = None,
    ) -> PerceptionSnapshot:
        """Analiza un frame en escala de grises y actualiza presencia/movimiento."""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._brightness = float(brightness)
            self._frames_analyzed += 1

            if robot_moving:
                # Anula ego-movimiento durante y 0,6 s después de mover motores.
                self._last_robot_moving_mono = ts
                if gray_small is not None and gray_small.size > 0:
                    self._prev_frame = np.asarray(gray_small, dtype=np.int16)
                self._ema_motion *= 0.5
                self._motion_zone = "none"
                return self._build_snapshot_locked(ts)

            if (ts - self._last_robot_moving_mono) < 0.85:
                if gray_small is not None and gray_small.size > 0:
                    self._prev_frame = np.asarray(gray_small, dtype=np.int16)
                return self._build_snapshot_locked(ts)

            if gray_small is not None and gray_small.ndim == 2 and gray_small.size > 0:
                curr = np.asarray(gray_small, dtype=np.int16)
                if self._prev_frame is not None and self._prev_frame.shape == curr.shape:
                    diff = np.abs(curr - self._prev_frame)
                    raw_motion = float(diff.mean())
                    if self._noise_floor is None:
                        self._noise_floor = min(raw_motion, 6.0)
                    elif raw_motion < (self._noise_floor + self._motion_threshold):
                        # Adapta el piso de ruido ISO de la cámara en escena quieta.
                        self._noise_floor = max(
                            0.0,
                            min(8.0, 0.90 * self._noise_floor + 0.10 * raw_motion),
                        )

                    net_motion = max(0.0, raw_motion - (self._noise_floor or 0.0))
                    self._ema_motion = 0.45 * net_motion + 0.55 * self._ema_motion

                    if net_motion >= self._motion_threshold:
                        cols = curr.shape[1]
                        t1 = max(1, cols // 3)
                        t2 = max(t1 + 1, (2 * cols) // 3)
                        z_left = float(diff[:, :t1].mean())
                        z_center = float(diff[:, t1:t2].mean())
                        z_right = float(diff[:, t2:].mean())
                        if z_left >= z_center and z_left >= z_right:
                            self._motion_zone = "left"
                        elif z_right >= z_center and z_right >= z_left:
                            self._motion_zone = "right"
                        else:
                            self._motion_zone = "center"
                        self._register_activity_locked(ts)
                    else:
                        if self._ema_motion < (self._motion_threshold * 0.45):
                            self._motion_zone = "none"
                self._prev_frame = curr

            return self._build_snapshot_locked(ts)

    def _register_activity_locked(self, ts: float) -> None:
        if self._last_activity_mono is None:
            self._desk_session_start_mono = ts
            self._pending_just_arrived = True
        else:
            absence = ts - self._last_activity_mono
            if absence >= self._absence_greet_s:
                self._pending_just_arrived = True
            if absence >= self._session_reset_absence_s or self._desk_session_start_mono is None:
                self._desk_session_start_mono = ts
        self._last_activity_mono = ts

    def snapshot(self, *, now: float | None = None) -> PerceptionSnapshot:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            return self._build_snapshot_locked(ts)

    def _build_snapshot_locked(self, ts: float) -> PerceptionSnapshot:
        if self._last_activity_mono is None:
            presence = False
            absence_s = 0.0
            desk_min = 0.0
        else:
            absence_s = max(0.0, ts - self._last_activity_mono)
            presence = absence_s <= self._presence_hold_s
            if absence_s >= self._session_reset_absence_s:
                self._desk_session_start_mono = None
                desk_min = 0.0
            elif self._desk_session_start_mono is not None and presence:
                desk_min = max(0.0, (ts - self._desk_session_start_mono) / 60.0)
            else:
                desk_min = (
                    max(0.0, (self._last_activity_mono - self._desk_session_start_mono) / 60.0)
                    if self._desk_session_start_mono is not None
                    else 0.0
                )

        return PerceptionSnapshot(
            presence_detected=presence,
            motion_score=self._ema_motion,
            noise_floor=self._noise_floor or 0.0,
            motion_zone=self._motion_zone,
            lighting_level=self.classify_lighting(self._brightness),
            brightness=self._brightness,
            desk_session_min=desk_min,
            absence_duration_s=absence_s,
            just_arrived=self._pending_just_arrived,
            frames_analyzed=self._frames_analyzed,
        )
