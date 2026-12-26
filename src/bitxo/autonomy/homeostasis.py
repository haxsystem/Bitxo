"""Motor homeostático continuo para modular la personalidad y ritmo de Bitxo."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any


def _clamp(value: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, float(value)))


@dataclass(frozen=True)
class HomeostaticSnapshot:
    """Instantánea de variables internas del compañero."""

    energy: float
    curiosity: float
    boredom: float
    affinity: float
    desk_fatigue_min: float
    mood: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "energy": round(self.energy, 3),
            "curiosity": round(self.curiosity, 3),
            "boredom": round(self.boredom, 3),
            "affinity": round(self.affinity, 3),
            "desk_fatigue_min": round(self.desk_fatigue_min, 1),
            "mood": self.mood,
        }


class HomeostaticEngine:
    """Actualiza energía, curiosidad, aburrimiento, afinidad y fatiga de escritorio."""

    def __init__(
        self,
        *,
        energy: float = 0.85,
        curiosity: float = 0.55,
        boredom: float = 0.15,
        affinity: float = 0.60,
        desk_fatigue_min: float = 0.0,
    ) -> None:
        self._lock = threading.RLock()
        self._energy = _clamp(energy)
        self._curiosity = _clamp(curiosity)
        self._boredom = _clamp(boredom)
        self._affinity = _clamp(affinity, 0.15, 1.0)
        self._desk_fatigue_min = max(0.0, float(desk_fatigue_min))
        self._mood = "neutral"

    def step(
        self,
        *,
        dt_s: float,
        mode: str,
        battery_percent: int | None,
        is_on_charger: bool,
        presence_detected: bool,
        motion_score: float,
        desk_session_min: float,
        fatigue_nudge_min: float,
    ) -> HomeostaticSnapshot:
        """Evoluciona el estado homeostático en función del contexto real."""
        dt = max(0.0, min(60.0, float(dt_s)))
        dt_min = dt / 60.0
        with self._lock:
            if battery_percent is not None:
                target_energy = _clamp(battery_percent / 100.0)
                if is_on_charger:
                    target_energy = max(target_energy, min(1.0, self._energy + 0.04 * dt_min))
                self._energy = _clamp(0.7 * self._energy + 0.3 * target_energy)
            elif is_on_charger:
                self._energy = _clamp(self._energy + 0.03 * dt_min)

            # Curiosidad sube con presencia/movimiento real (> ruido ISO) o modo juego.
            if mode == "focus":
                self._curiosity = _clamp(self._curiosity - 0.04 * dt_min, 0.15, 0.65)
                self._boredom = _clamp(self._boredom - 0.06 * dt_min, 0.0, 0.25)
            else:
                if presence_detected and motion_score >= 2.5:
                    self._curiosity = _clamp(self._curiosity + 0.10 * dt_min)
                elif mode == "play":
                    self._curiosity = _clamp(self._curiosity + 0.06 * dt_min)
                else:
                    self._curiosity = _clamp(self._curiosity - 0.025 * dt_min, 0.20, 1.0)

                boredom_rate = 0.18 if mode == "play" else 0.10
                if not presence_detected:
                    boredom_rate *= 1.35
                self._boredom = _clamp(self._boredom + boredom_rate * dt_min)

            self._desk_fatigue_min = max(0.0, float(desk_session_min))
            self._mood = self._derive_mood_locked(
                mode=mode,
                is_on_charger=is_on_charger,
                fatigue_nudge_min=fatigue_nudge_min,
            )
            return self._snapshot_locked()

    def on_manual_interaction(self) -> HomeostaticSnapshot:
        """El usuario interactúa: baja el aburrimiento y refuerza levemente la afinidad."""
        with self._lock:
            self._boredom = _clamp(self._boredom - 0.22)
            self._curiosity = _clamp(self._curiosity + 0.06)
            self._affinity = _clamp(self._affinity + 0.008, 0.15, 1.0)
            return self._snapshot_locked()

    def on_episode_completed(self, episode_type: str) -> HomeostaticSnapshot:
        """Solo iniciativas reales o desahogos descargan aburrimiento; parpadeos pasivos no."""
        with self._lock:
            if episode_type in ("greeting", "fatigue_nudge", "playful_spark"):
                self._boredom = _clamp(self._boredom - 0.28)
                self._curiosity = _clamp(self._curiosity - 0.08, 0.15, 1.0)
            elif episode_type == "boredom_vent":
                self._boredom = _clamp(self._boredom - 0.38)
            elif episode_type == "mode_transition":
                self._boredom = _clamp(self._boredom - 0.12)
            return self._snapshot_locked()

    def on_user_feedback(self, feedback: str) -> HomeostaticSnapshot:
        """Ajusta afinidad y aburrimiento según feedback explícito del usuario."""
        with self._lock:
            if feedback == "helped":
                self._affinity = _clamp(self._affinity + 0.04, 0.15, 1.0)
                self._boredom = _clamp(self._boredom - 0.30)
                self._desk_fatigue_min = 0.0
            elif feedback == "not_now":
                self._affinity = _clamp(self._affinity - 0.015, 0.15, 1.0)
                self._curiosity = _clamp(self._curiosity - 0.12, 0.15, 1.0)
            elif feedback == "focus_now":
                self._boredom = _clamp(self._boredom - 0.20)
                self._curiosity = _clamp(self._curiosity - 0.15, 0.15, 0.65)
            return self._snapshot_locked()

    def _derive_mood_locked(
        self,
        *,
        mode: str,
        is_on_charger: bool,
        fatigue_nudge_min: float,
    ) -> str:
        if self._energy < 0.22 and not is_on_charger:
            return "tired"
        if mode == "focus":
            return "focused_calm"
        if self._desk_fatigue_min >= fatigue_nudge_min:
            return "caring_nudge"
        if mode == "play" or (self._curiosity >= 0.72 and self._energy >= 0.45):
            return "playful"
        if self._boredom >= 0.65:
            return "ironic_bored"
        if self._curiosity >= 0.55:
            return "curious"
        return "neutral"

    def snapshot(self) -> HomeostaticSnapshot:
        with self._lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> HomeostaticSnapshot:
        return HomeostaticSnapshot(
            energy=self._energy,
            curiosity=self._curiosity,
            boredom=self._boredom,
            affinity=self._affinity,
            desk_fatigue_min=self._desk_fatigue_min,
            mood=self._mood,
        )
