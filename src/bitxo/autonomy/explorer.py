"""Explorador prudente de escritorio protegido por el Guardián anticaídas de 4 capas."""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass
from typing import Any

from bitxo.robot import BitxoRobotClient


@dataclass(frozen=True)
class ExploreStepResult:
    """Resultado trazable de un paso de exploración segura sobre el escritorio."""

    action: str  # 'scan_turn' | 'step_forward' | 'return_home_turn' | 'obstacle_avoid' | 'blocked_geofence'
    executed: bool
    obstacle_detected: bool
    moved_mm: float
    detail: dict[str, Any]


class DeskExplorer:
    """Ejecuta recorridos cortos y prudentes descubriendo espacio libre y obstáculos.

    Invariantes de seguridad:
    - Toda orden de orugas pasa obligatoriamente por BitxoRobotClient.safe_drive().
    - Jamás se mueve sobre la base de carga, sin superficie verificada o con emergencia activa.
    - Respeta radio máximo desde el origen (explore_max_radius_mm) girando de vuelta al centro.
    - Detecta choques/atascos por delta de odometría (<3,5 mm) marcando 'obstacle' en mapa 2D.
    """

    def __init__(self, robot: BitxoRobotClient) -> None:
        self.robot = robot
        self._step_index = 0
        self._turn_sign = 1.0

    def execute_step(
        self,
        *,
        max_radius_mm: float,
        step_speed_mmps: float,
        step_duration_s: float,
        cancel_evt: threading.Event,
    ) -> ExploreStepResult:
        if cancel_evt.is_set() or not self.robot.connected:
            return ExploreStepResult("cancelled", False, False, 0.0, {})

        tel = self.robot.latest_telemetry
        if tel is None or tel.is_on_charger:
            return ExploreStepResult("blocked_charger", False, False, 0.0, {})

        pose = tel.pose
        radius = math.hypot(pose.x_mm, pose.y_mm)

        # Si alcanzó el borde del radio seguro de exploración, gira apuntando al origen (0, 0).
        if radius >= max(80.0, float(max_radius_mm)):
            angle_to_origin = math.atan2(-pose.y_mm, -pose.x_mm)
            diff = math.atan2(
                math.sin(angle_to_origin - pose.angle_rad),
                math.cos(angle_to_origin - pose.angle_rad),
            )
            if abs(diff) > 0.45:
                turn_sign = 1.0 if diff > 0 else -1.0
                turn_speed = min(40.0, max(28.0, float(step_speed_mmps)))
                outcome = self.robot.safe_drive(
                    -turn_speed * turn_sign,
                    turn_speed * turn_sign,
                    duration_s=0.45,
                )
                return ExploreStepResult(
                    action="return_home_turn",
                    executed=outcome.executed,
                    obstacle_detected=False,
                    moved_mm=0.0,
                    detail={"radius_mm": round(radius, 1)},
                )

        self._step_index = (self._step_index + 1) % 3

        # Paso 0: giro suave de escaneo visual en el sitio (sin desplazarse).
        if self._step_index == 0:
            self._turn_sign *= -1.0
            turn_speed = min(38.0, max(26.0, float(step_speed_mmps)))
            outcome = self.robot.safe_drive(
                -turn_speed * self._turn_sign,
                turn_speed * self._turn_sign,
                duration_s=0.35,
            )
            if not cancel_evt.is_set():
                try:
                    self.robot.set_head_angle_deg(24.0 if self._turn_sign > 0 else 10.0)
                except Exception:
                    pass
            return ExploreStepResult(
                action="scan_turn",
                executed=outcome.executed,
                obstacle_detected=False,
                moved_mm=0.0,
                detail={"direction": "left" if self._turn_sign > 0 else "right"},
            )

        # Pasos 1 y 2: avance corto prudente con detección de geocerca y choque/obstáculo.
        speed = min(45.0, max(22.0, float(step_speed_mmps)))
        duration = min(0.8, max(0.3, float(step_duration_s)))
        start_pose = pose

        outcome = self.robot.safe_drive(speed, speed, duration_s=duration)
        if not outcome.executed:
            # Bloqueado por geocerca de borde/abismo: girar hacia el lado opuesto sin insistir.
            self._turn_sign *= -1.0
            if not cancel_evt.is_set():
                turn_speed = min(38.0, max(26.0, speed))
                self.robot.safe_drive(
                    -turn_speed * self._turn_sign,
                    turn_speed * self._turn_sign,
                    duration_s=0.48,
                )
            return ExploreStepResult(
                action="blocked_geofence",
                executed=False,
                obstacle_detected=False,
                moved_mm=0.0,
                detail={"reason": outcome.validation.reason_key},
            )

        # Pequeña espera cancelable para recibir odometría actualizada tras el paso.
        cancel_evt.wait(timeout=0.12)
        after_tel = self.robot.latest_telemetry
        moved_mm = (
            start_pose.distance_to(after_tel.pose)
            if after_tel is not None
            else (speed * duration)
        )

        # Si el desplazamiento real fue mínimo (<3,5 mm), asumimos choque contra obstáculo físico.
        if after_tel is not None and not cancel_evt.is_set() and moved_mm < 3.5:
            ahead = after_tel.pose.project(38.0)
            self.robot.guardian.spatial_map.mark_obstacle(ahead.x_mm, ahead.y_mm)
            try:
                self.robot.show_expression("unimpressed", transition_steps=1)
                self.robot.play_sfx("ironic_sigh", force=False)
            except Exception:
                pass
            # Retrocede corto solo si la zona trasera está validada, luego gira 90° para rodear.
            self.robot.safe_drive(-32.0, -32.0, duration_s=0.35)
            if not cancel_evt.is_set():
                self._turn_sign *= -1.0
                self.robot.safe_drive(
                    -38.0 * self._turn_sign,
                    38.0 * self._turn_sign,
                    duration_s=0.55,
                )
            return ExploreStepResult(
                action="obstacle_avoid",
                executed=True,
                obstacle_detected=True,
                moved_mm=round(moved_mm, 1),
                detail={"obstacle_x_mm": round(ahead.x_mm, 1), "obstacle_y_mm": round(ahead.y_mm, 1)},
            )

        return ExploreStepResult(
            action="step_forward",
            executed=True,
            obstacle_detected=False,
            moved_mm=round(moved_mm, 1),
            detail={"radius_mm": round(radius, 1)},
        )
