"""Módulo de control de hardware, telemetría, anticaídas y OLED para Cozmo 1.0."""

from bitxo.robot.client import (
    BitxoRobotClient,
    CameraFramePacket,
    DriveOutcome,
    PyCozmoTransport,
    RobotConnectionError,
    RobotTransport,
    encode_camera_image,
)
from bitxo.robot.oled import OledExpressionEngine, downsample_for_cozmo, frame_to_pil_image, render_ascii
from bitxo.robot.safety import (
    CalibrationOutcome,
    CliffSafetyGuardian,
    DriveValidation,
    ReflexActionType,
    ReflexDirective,
    SafetyVerdict,
)
from bitxo.robot.spatial_map import GridCoord, SpatialGuardMap
from bitxo.robot.telemetry import (
    BatteryAssessment,
    Pose2D,
    RobotStatusFlag,
    RobotTelemetry,
    assess_battery,
    extract_cliff_channels,
    extract_cliff_value,
    telemetry_from_pycozmo_packet,
)

__all__ = [
    "BatteryAssessment",
    "BitxoRobotClient",
    "CalibrationOutcome",
    "CameraFramePacket",
    "CliffSafetyGuardian",
    "DriveOutcome",
    "DriveValidation",
    "GridCoord",
    "OledExpressionEngine",
    "Pose2D",
    "PyCozmoTransport",
    "ReflexActionType",
    "ReflexDirective",
    "RobotConnectionError",
    "RobotStatusFlag",
    "RobotTelemetry",
    "RobotTransport",
    "SafetyVerdict",
    "SpatialGuardMap",
    "assess_battery",
    "downsample_for_cozmo",
    "encode_camera_image",
    "extract_cliff_channels",
    "extract_cliff_value",
    "frame_to_pil_image",
    "render_ascii",
    "telemetry_from_pycozmo_packet",
]
