"""Capa de autonomía híbrida, ciclo de vida headless, señales físicas y exploración segura."""

from bitxo.autonomy.arbitrator import (
    VALID_AUTONOMY_MODES,
    ArbitratorSnapshot,
    ControlArbitrator,
    ControlLevel,
)
from bitxo.autonomy.engine import MODE_AMBIENT_LIGHTS, VALID_LIFECYCLE_STATES, AutonomyEngine
from bitxo.autonomy.explorer import DeskExplorer, ExploreStepResult
from bitxo.autonomy.homeostasis import HomeostaticEngine, HomeostaticSnapshot
from bitxo.autonomy.perception import PerceptionSnapshot, PresenceMotionDetector
from bitxo.autonomy.routines import VALID_ROUTINES, RoutineOutcome
from bitxo.autonomy.signals import (
    ButtonSignalDetector,
    LiftTouchDetector,
    SignalEvent,
    VisualSignalDetector,
)

__all__ = [
    "ArbitratorSnapshot",
    "AutonomyEngine",
    "ButtonSignalDetector",
    "ControlArbitrator",
    "ControlLevel",
    "DeskExplorer",
    "ExploreStepResult",
    "HomeostaticEngine",
    "HomeostaticSnapshot",
    "LiftTouchDetector",
    "MODE_AMBIENT_LIGHTS",
    "PerceptionSnapshot",
    "PresenceMotionDetector",
    "RoutineOutcome",
    "SignalEvent",
    "VALID_AUTONOMY_MODES",
    "VALID_LIFECYCLE_STATES",
    "VALID_ROUTINES",
    "VisualSignalDetector",
]
