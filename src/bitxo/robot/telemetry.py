"""Modelos de telemetría y diagnóstico de batería/sensores de Cozmo 1.0."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from enum import IntFlag
from typing import Any


class RobotStatusFlag(IntFlag):
    """Máscara oficial de bits del campo status en el firmware de Anki Cozmo."""

    IS_MOVING = 0x0001
    IS_CARRYING_BLOCK = 0x0002
    IS_PICKING_OR_PLACING = 0x0004
    IS_PICKED_UP = 0x0008
    IS_BODY_ACC_MODE = 0x0010
    IS_FALLING = 0x0020
    IS_ANIMATING = 0x0040
    IS_PATHING = 0x0080
    LIFT_IN_POS = 0x0100
    HEAD_IN_POS = 0x0200
    IS_ANIM_BUFFER_FULL = 0x0400
    IS_ANIMATING_IDLE = 0x0800
    IS_ON_CHARGER = 0x1000
    IS_CHARGING = 0x2000
    IS_CLIFF_DETECTED = 0x4000
    ARE_WHEELS_MOVING = 0x8000


@dataclass(frozen=True)
class Pose2D:
    """Posición y orientación 2D estimada del robot en milímetros y radianes."""

    x_mm: float = 0.0
    y_mm: float = 0.0
    angle_rad: float = 0.0

    def project(self, distance_mm: float) -> Pose2D:
        """Proyecta un punto hacia adelante (>0) o hacia atrás (<0) según orientación."""
        return Pose2D(
            x_mm=self.x_mm + distance_mm * math.cos(self.angle_rad),
            y_mm=self.y_mm + distance_mm * math.sin(self.angle_rad),
            angle_rad=self.angle_rad,
        )

    def distance_to(self, other: Pose2D) -> float:
        return math.hypot(self.x_mm - other.x_mm, self.y_mm - other.y_mm)


@dataclass(frozen=True)
class RobotTelemetry:
    """Instantánea normalizada de un paquete RobotState de Cozmo."""

    timestamp_ms: int
    pose: Pose2D
    battery_voltage: float
    cliff_raw: float
    head_angle_rad: float
    lift_height_mm: float
    lwheel_speed_mmps: float
    rwheel_speed_mmps: float
    accel_x: float
    accel_y: float
    accel_z: float
    gyro_x: float
    gyro_y: float
    gyro_z: float
    status_flags: int = 0
    cliff_channels: tuple[float, ...] = ()
    backpack_touch_raw: int = 0

    @property
    def head_angle_deg(self) -> float:
        return math.degrees(self.head_angle_rad)

    @property
    def is_on_charger(self) -> bool:
        return bool(self.status_flags & (RobotStatusFlag.IS_ON_CHARGER | RobotStatusFlag.IS_CHARGING))

    @property
    def is_charging(self) -> bool:
        return bool(self.status_flags & RobotStatusFlag.IS_CHARGING)

    @property
    def is_picked_up_flag(self) -> bool:
        return bool(self.status_flags & RobotStatusFlag.IS_PICKED_UP)

    @property
    def is_falling_flag(self) -> bool:
        return bool(self.status_flags & RobotStatusFlag.IS_FALLING)

    @property
    def is_cliff_detected_flag(self) -> bool:
        return bool(self.status_flags & RobotStatusFlag.IS_CLIFF_DETECTED)


@dataclass(frozen=True)
class BatteryAssessment:
    """Evaluación legible del estado de la batería LiPo de Cozmo."""

    voltage: float
    percent: int
    status: str  # 'charging' | 'good' | 'low' | 'critical'
    i18n_key: str


def extract_cliff_channels(cliff_data_raw: Any) -> tuple[float, ...]:
    """Devuelve todos los canales IR numéricos contenidos en cliff_data_raw."""
    if isinstance(cliff_data_raw, (int, float)):
        return (float(cliff_data_raw),)
    if isinstance(cliff_data_raw, Sequence) and not isinstance(cliff_data_raw, (str, bytes)):
        numeric = tuple(float(v) for v in cliff_data_raw if isinstance(v, (int, float)))
        if not numeric:
            raise ValueError("cliff_data_raw no contiene lecturas numéricas válidas.")
        return numeric
    raise TypeError(f"Formato no soportado para cliff_data_raw: {type(cliff_data_raw)!r}")


def extract_cliff_value(
    cliff_data_raw: Any,
    active_channels: Sequence[int] = (0,),
) -> float:
    """Extrae la lectura IR conservadora únicamente desde los canales físicos activos.

    En Cozmo 1.0 (HW v4), cliff_data_raw llega como [val, 0, 0, 0] porque solo existe
    un sensor físico en el índice 0. Filtrar por active_channels evita que los canales
    sin sensor (0) contaminen la lectura.
    """
    channels = extract_cliff_channels(cliff_data_raw)
    selected = [channels[idx] for idx in active_channels if 0 <= idx < len(channels)]
    if not selected:
        raise ValueError(
            f"Ningún canal IR activo {list(active_channels)} existe en cliff_data_raw={channels}."
        )
    return min(selected)


def telemetry_from_pycozmo_packet(
    pkt: Any,
    active_cliff_channels: Sequence[int] = (0,),
) -> RobotTelemetry:
    """Convierte un paquete pycozmo.protocol_encoder.RobotState en RobotTelemetry."""
    raw_cliff = getattr(pkt, "cliff_data_raw", (0,))
    channels = extract_cliff_channels(raw_cliff)
    return RobotTelemetry(
        timestamp_ms=int(getattr(pkt, "timestamp", 0)),
        pose=Pose2D(
            x_mm=float(getattr(pkt, "pose_x", 0.0)),
            y_mm=float(getattr(pkt, "pose_y", 0.0)),
            angle_rad=float(getattr(pkt, "pose_angle_rad", 0.0)),
        ),
        battery_voltage=float(getattr(pkt, "battery_voltage", 0.0)),
        cliff_raw=extract_cliff_value(channels, active_channels=active_cliff_channels),
        cliff_channels=channels,
        head_angle_rad=float(getattr(pkt, "head_angle_rad", 0.0)),
        lift_height_mm=float(getattr(pkt, "lift_height_mm", 0.0)),
        lwheel_speed_mmps=float(getattr(pkt, "lwheel_speed_mmps", 0.0)),
        rwheel_speed_mmps=float(getattr(pkt, "rwheel_speed_mmps", 0.0)),
        accel_x=float(getattr(pkt, "accel_x", 0.0)),
        accel_y=float(getattr(pkt, "accel_y", 0.0)),
        accel_z=float(getattr(pkt, "accel_z", 9800.0)),
        gyro_x=float(getattr(pkt, "gyro_x", 0.0)),
        gyro_y=float(getattr(pkt, "gyro_y", 0.0)),
        gyro_z=float(getattr(pkt, "gyro_z", 0.0)),
        status_flags=int(getattr(pkt, "status", 0)),
        backpack_touch_raw=int(getattr(pkt, "backpack_touch_sensor_raw", 0)),
    )


def assess_battery(
    voltage: float,
    *,
    low_volts: float,
    critical_volts: float,
    charging_volts: float,
    on_charger_flag: bool = False,
) -> BatteryAssessment:
    """Evalúa salud y porcentaje aproximado de batería LiPo (1S 3.5V–4.2V)."""
    # Mapeo lineal acotado entre 3.50V (0%) y 4.15V (100%).
    clamped = max(3.50, min(4.15, voltage))
    percent = round(((clamped - 3.50) / (4.15 - 3.50)) * 100)

    if on_charger_flag or voltage >= charging_volts:
        return BatteryAssessment(
            voltage=round(voltage, 2),
            percent=100 if voltage >= charging_volts else percent,
            status="charging",
            i18n_key="battery.status.charging",
        )
    if voltage <= critical_volts:
        return BatteryAssessment(
            voltage=round(voltage, 2),
            percent=percent,
            status="critical",
            i18n_key="battery.status.critical",
        )
    if voltage <= low_volts:
        return BatteryAssessment(
            voltage=round(voltage, 2),
            percent=percent,
            status="low",
            i18n_key="battery.status.low",
        )
    return BatteryAssessment(
        voltage=round(voltage, 2),
        percent=percent,
        status="good",
        i18n_key="battery.status.good",
    )
