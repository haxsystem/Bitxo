"""Coreografías y rutinas anti-ansiedad multi-actuador (nivel L2, interrumpibles <50 ms)."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any

from bitxo.autonomy.perception import PresenceMotionDetector
from bitxo.autonomy.signals import LiftTouchDetector
from bitxo.robot import BitxoRobotClient

VALID_ROUTINES: tuple[str, ...] = (
    "breathing_446",
    "high_five_lift",
    "stretch_dance",
    "eye_rest_20s",
)


@dataclass(frozen=True)
class RoutineOutcome:
    """Resultado de una rutina guiada o activación física L2."""

    code: str
    completed: bool
    user_engaged: bool
    detail: dict[str, Any]


def _safe_call(fn: Any, *args: Any, **kwargs: Any) -> None:
    try:
        fn(*args, **kwargs)
    except Exception:
        pass


def run_breathing_446(
    *,
    robot: BitxoRobotClient,
    cancel_evt: threading.Event,
    cycles: int = 2,
    inhale_s: float = 4.0,
    hold_s: float = 4.0,
    exhale_s: float = 6.0,
) -> RoutineOutcome:
    """Guía respiración 4-4-6 sincronizando brazo, cabeza, LEDs cian, OLED y tonos suaves."""
    _safe_call(robot.set_backpack_preset, "calm_cyan")
    _safe_call(robot.show_expression, "neutral", transition_steps=1)

    for _ in range(max(1, cycles)):
        if cancel_evt.is_set():
            return RoutineOutcome("breathing_446", False, False, {"phase": "cancelled"})

        # Inhala (4 s): brazo y cabeza suben suavemente + tono suave de inhalación.
        _safe_call(robot.show_expression, "amused", transition_steps=1)
        _safe_call(robot.set_head_angle_deg, 30.0)
        _safe_call(robot.set_lift_height_mm, 84.0)
        _safe_call(robot.play_sfx, "breath_inhale", force=False)
        if cancel_evt.wait(timeout=max(0.1, inhale_s)):
            return RoutineOutcome("breathing_446", False, False, {"phase": "inhale_cancelled"})

        # Sostiene (4 s): mirada tranquila.
        _safe_call(robot.show_expression, "neutral", transition_steps=1)
        if cancel_evt.wait(timeout=max(0.1, hold_s)):
            return RoutineOutcome("breathing_446", False, False, {"phase": "hold_cancelled"})

        # Exhala (6 s): brazo y cabeza bajan relajados + tono suave de exhalación.
        _safe_call(robot.show_expression, "sleepy", transition_steps=1)
        _safe_call(robot.set_head_angle_deg, 6.0)
        _safe_call(robot.set_lift_height_mm, 34.0)
        _safe_call(robot.play_sfx, "breath_exhale", force=False)
        if cancel_evt.wait(timeout=max(0.1, exhale_s)):
            return RoutineOutcome("breathing_446", False, False, {"phase": "exhale_cancelled"})

    _safe_call(robot.show_expression, "amused", transition_steps=1)
    _safe_call(robot.set_head_angle_deg, 18.0)
    _safe_call(robot.play_sfx, "happy_chirp", force=False)
    return RoutineOutcome("breathing_446", True, True, {"cycles": cycles})


def run_high_five_lift(
    *,
    robot: BitxoRobotClient,
    lift_detector: LiftTouchDetector,
    perception: PresenceMotionDetector,
    cancel_evt: threading.Event,
    wait_s: float = 6.0,
    allow_wiggle: bool = False,
) -> RoutineOutcome:
    """Invita a chocar los cinco levantando el brazo y detectando el toque físico o gesto."""
    _safe_call(robot.set_backpack_preset, "happy_green")
    _safe_call(robot.show_expression, "amused", transition_steps=1)
    _safe_call(robot.set_head_angle_deg, 26.0)
    _safe_call(robot.set_lift_height_mm, 84.0)
    _safe_call(robot.play_sfx, "curious_beep", force=False)

    touch_evt = lift_detector.arm(duration_s=wait_s + 1.0)
    engaged = False
    try:
        elapsed = 0.0
        step = 0.15
        while elapsed < wait_s:
            if cancel_evt.is_set():
                return RoutineOutcome("high_five_lift", False, False, {"reason": "cancelled"})
            if touch_evt.is_set():
                engaged = True
                break
            if elapsed >= 1.2 and perception.snapshot().motion_score >= 5.5:
                engaged = True
                break
            if cancel_evt.wait(timeout=step):
                return RoutineOutcome("high_five_lift", False, False, {"reason": "cancelled"})
            elapsed += step
    finally:
        lift_detector.disarm()

    if engaged:
        _safe_call(robot.play_sfx, "high_five", force=False)
        _safe_call(robot.set_lift_height_mm, 34.0)
        if allow_wiggle and not cancel_evt.is_set():
            _safe_call(robot.safe_drive, -36.0, 36.0, duration_s=0.22)
            if not cancel_evt.is_set():
                _safe_call(robot.safe_drive, 36.0, -36.0, duration_s=0.22)
        _safe_call(robot.show_expression, "amused", transition_steps=1)
        return RoutineOutcome("high_five_lift", True, True, {"engaged": True})

    # Si no chocaste los cinco: reacción irónica graciosa bajando el brazo.
    _safe_call(robot.show_expression, "unimpressed", transition_steps=1)
    _safe_call(robot.set_lift_height_mm, 34.0)
    _safe_call(robot.set_head_angle_deg, 8.0)
    _safe_call(robot.play_sfx, "ironic_sigh", force=False)
    return RoutineOutcome("high_five_lift", True, False, {"engaged": False})


def run_stretch_dance(
    *,
    robot: BitxoRobotClient,
    cancel_evt: threading.Event,
    allow_wiggle: bool = False,
) -> RoutineOutcome:
    """Coreografía 'Muévete conmigo' usando todos los actuadores para cortar fatiga de escritorio."""
    _safe_call(robot.set_backpack_preset, "happy_green")
    _safe_call(robot.show_expression, "amused", transition_steps=1)
    _safe_call(robot.play_sfx, "happy_chirp", force=False)

    steps = (
        (28.0, 76.0, "amused", -36.0, 36.0),
        (8.0, 42.0, "sarcastic", 36.0, -36.0),
        (32.0, 84.0, "amused", -34.0, 34.0),
        (14.0, 34.0, "amused", 34.0, -34.0),
    )
    for head_deg, lift_mm, expr, l_spd, r_spd in steps:
        if cancel_evt.is_set():
            return RoutineOutcome("stretch_dance", False, False, {"reason": "cancelled"})
        _safe_call(robot.show_expression, expr, transition_steps=1)
        _safe_call(robot.set_head_angle_deg, head_deg)
        _safe_call(robot.set_lift_height_mm, lift_mm)
        if allow_wiggle and not cancel_evt.is_set():
            _safe_call(robot.safe_drive, l_spd, r_spd, duration_s=0.22)
        if cancel_evt.wait(timeout=0.35):
            return RoutineOutcome("stretch_dance", False, False, {"reason": "cancelled"})

    _safe_call(robot.set_backpack_preset, "calm_cyan")
    _safe_call(robot.play_sfx, "high_five", force=False)
    return RoutineOutcome("stretch_dance", True, True, {"actuators": "all"})


def run_eye_rest_20s(
    *,
    robot: BitxoRobotClient,
    cancel_evt: threading.Event,
    duration_s: float = 20.0,
) -> RoutineOutcome:
    """Guía descanso visual 20-20-20 (mirar a 6 m durante 20 s) con señal lumínica suave."""
    _safe_call(robot.set_backpack_preset, "calm_cyan")
    _safe_call(robot.show_expression, "side_eye", transition_steps=1)
    _safe_call(robot.set_head_angle_deg, 32.0)
    _safe_call(robot.set_lift_height_mm, 54.0)
    _safe_call(robot.play_sfx, "alert_soft", force=False)

    half = max(0.2, duration_s / 2.0)
    if cancel_evt.wait(timeout=half):
        return RoutineOutcome("eye_rest_20s", False, False, {"phase": "first_half"})
    _safe_call(robot.blink)
    if cancel_evt.wait(timeout=half):
        return RoutineOutcome("eye_rest_20s", False, False, {"phase": "second_half"})

    _safe_call(robot.set_lift_height_mm, 34.0)
    _safe_call(robot.set_head_angle_deg, 16.0)
    _safe_call(robot.show_expression, "amused", transition_steps=1)
    _safe_call(robot.play_sfx, "happy_chirp", force=False)
    return RoutineOutcome("eye_rest_20s", True, True, {"duration_s": duration_s})
