"""Mapa espacial 2D y geocerca virtual anticaídas persistida en SQLite."""

from __future__ import annotations

import math
from dataclasses import dataclass

from bitxo.db.repositories import SpatialMapRepository
from bitxo.robot.telemetry import Pose2D


@dataclass(frozen=True)
class GridCoord:
    """Coordenada discreta de una celda en el mapa 2D."""

    gx: int
    gy: int


class SpatialGuardMap:
    """Grilla 2D de ocupación para registrar zonas seguras, bordes de abismo y obstáculos."""

    def __init__(
        self,
        *,
        cell_size_mm: float = 25.0,
        cliff_margin_mm: float = 70.0,
        sensor_front_offset_mm: float = 32.0,
        repository: SpatialMapRepository | None = None,
        profile_id: int | None = None,
    ) -> None:
        if cell_size_mm <= 0:
            raise ValueError("cell_size_mm debe ser mayor que cero.")
        if cliff_margin_mm < 0:
            raise ValueError("cliff_margin_mm no puede ser negativo.")
        self.cell_size_mm = float(cell_size_mm)
        self.cliff_margin_mm = float(cliff_margin_mm)
        self.sensor_front_offset_mm = float(sensor_front_offset_mm)
        self._repo = repository
        self._profile_id = profile_id
        self._cells: dict[GridCoord, str] = {}
        self._revision: int = 0

        if self._repo is not None and self._profile_id is not None:
            self.load_from_db(self._profile_id)

    @property
    def revision(self) -> int:
        return self._revision

    def set_cliff_margin_mm(self, margin_mm: float) -> None:
        if margin_mm < 0:
            raise ValueError("cliff_margin_mm no puede ser negativo.")
        self.cliff_margin_mm = float(margin_mm)
        self._revision += 1

    def clear(self) -> None:
        """Limpia el mapa espacial en memoria y en SQLite para el perfil activo."""
        self._cells.clear()
        if self._repo is not None and self._profile_id is not None:
            self._repo.clear_profile(self._profile_id)
        self._revision += 1

    def bind_profile(self, profile_id: int, *, load_existing: bool = True) -> None:
        """Asocia el mapa a un perfil de superficie persistido."""
        self._profile_id = profile_id
        self._cells.clear()
        if load_existing and self._repo is not None:
            self.load_from_db(profile_id)
        self._revision += 1

    def load_from_db(self, profile_id: int) -> None:
        if self._repo is None:
            return
        self._profile_id = profile_id
        self._cells.clear()
        for cell in self._repo.load_for_profile(profile_id):
            self._cells[GridCoord(cell.grid_x, cell.grid_y)] = cell.state
        self._revision += 1

    def world_to_grid(self, x_mm: float, y_mm: float) -> GridCoord:
        return GridCoord(
            gx=math.floor(x_mm / self.cell_size_mm),
            gy=math.floor(y_mm / self.cell_size_mm),
        )

    def grid_to_world_center(self, coord: GridCoord) -> tuple[float, float]:
        return (
            (coord.gx + 0.5) * self.cell_size_mm,
            (coord.gy + 0.5) * self.cell_size_mm,
        )

    def _set_cell(self, coord: GridCoord, state: str) -> None:
        # Un borde de abismo nunca se sobrescribe silenciosamente como seguro.
        if self._cells.get(coord) == "cliff" and state == "safe":
            return
        changed = self._cells.get(coord) != state
        self._cells[coord] = state
        if changed:
            self._revision += 1
        if changed and self._repo is not None and self._profile_id is not None:
            self._repo.upsert_cell(
                profile_id=self._profile_id,
                grid_x=coord.gx,
                grid_y=coord.gy,
                cell_size_mm=self.cell_size_mm,
                state=state,
            )

    def mark_robot_footprint_safe(self, pose: Pose2D) -> None:
        """Registra la huella física real de Cozmo apoyado en la mesa (centro, frente y parte trasera)."""
        for offset_mm in (-25.0, 0.0, self.sensor_front_offset_mm):
            pt = pose.project(offset_mm)
            self._set_cell(self.world_to_grid(pt.x_mm, pt.y_mm), "safe")

    def mark_cliff_ahead(self, pose: Pose2D) -> Pose2D:
        """Proyecta la posición exacta del sensor IR frontal y marca esa celda como abismo."""
        cliff_pose = pose.project(self.sensor_front_offset_mm)
        cliff_cell = self.world_to_grid(cliff_pose.x_mm, cliff_pose.y_mm)
        self._set_cell(cliff_cell, "cliff")
        return cliff_pose

    def mark_obstacle(self, x_mm: float, y_mm: float) -> None:
        self._set_cell(self.world_to_grid(x_mm, y_mm), "obstacle")

    def get_cell_state(self, x_mm: float, y_mm: float) -> str:
        """Devuelve 'safe', 'cliff', 'obstacle' o 'unknown'."""
        return self._cells.get(self.world_to_grid(x_mm, y_mm), "unknown")

    def cliff_points_mm(self) -> list[tuple[float, float]]:
        return [
            self.grid_to_world_center(coord)
            for coord, state in self._cells.items()
            if state == "cliff"
        ]

    def distance_to_nearest_cliff_mm(self, x_mm: float, y_mm: float) -> float | None:
        """Calcula la distancia euclidiana en mm al borde de abismo más cercano."""
        cliffs = self.cliff_points_mm()
        if not cliffs:
            return None
        return min(math.hypot(x_mm - cx, y_mm - cy) for cx, cy in cliffs)

    def is_within_cliff_margin(self, x_mm: float, y_mm: float) -> bool:
        """Indica si el punto invade la geocerca interna alrededor de algún borde."""
        nearest = self.distance_to_nearest_cliff_mm(x_mm, y_mm)
        return nearest is not None and nearest < self.cliff_margin_mm

    def is_path_clear_of_cliffs(self, start: Pose2D, distance_mm: float, steps: int = 8) -> bool:
        """Evalúa una trayectoria recta verificando la geocerca sin encerrar al robot.

        Si el robot quedó momentáneamente dentro del margen de un borde recién detectado,
        permite cualquier movimiento que se ALEJE estrictamente del abismo más cercano,
        pero bloquea cualquier avance que se acerque o invada un borde.
        """
        if distance_mm == 0:
            return True
        direction = 1.0 if distance_mm > 0 else -1.0
        start_sensor = start.project(self.sensor_front_offset_mm * direction)
        start_dist = self.distance_to_nearest_cliff_mm(start_sensor.x_mm, start_sensor.y_mm)
        end_sensor = start.project(distance_mm).project(self.sensor_front_offset_mm * direction)
        end_dist = self.distance_to_nearest_cliff_mm(end_sensor.x_mm, end_sensor.y_mm)

        # Si el movimiento aleja claramente al robot del borde más cercano, nunca bloquear el escape.
        moving_away_from_cliff = (
            start_dist is not None
            and end_dist is not None
            and end_dist > (start_dist + 2.0)
        )

        for step in range(1, max(1, steps) + 1):
            d = (distance_mm * step) / max(1, steps)
            sampled = start.project(d)
            check_point = sampled.project(self.sensor_front_offset_mm * direction)
            if self.get_cell_state(check_point.x_mm, check_point.y_mm) == "cliff":
                return False
            if not moving_away_from_cliff and self.is_within_cliff_margin(
                check_point.x_mm, check_point.y_mm
            ):
                return False
        return True

    def is_reverse_path_validated_safe(
        self, start: Pose2D, reverse_distance_mm: float, steps: int = 6
    ) -> bool:
        """Verifica que retroceder solo pise celdas ya recorridas y validadas como seguras."""
        if reverse_distance_mm <= 0:
            return True
        start_dist = self.distance_to_nearest_cliff_mm(start.x_mm, start.y_mm)
        end_point = start.project(-reverse_distance_mm)
        end_dist = self.distance_to_nearest_cliff_mm(end_point.x_mm, end_point.y_mm)
        moving_away_from_cliff = (
            start_dist is not None
            and end_dist is not None
            and end_dist > (start_dist + 2.0)
        )
        for step in range(1, max(1, steps) + 1):
            d = -(reverse_distance_mm * step) / max(1, steps)
            sampled = start.project(d)
            state = self.get_cell_state(sampled.x_mm, sampled.y_mm)
            if state != "safe":
                return False
            if not moving_away_from_cliff and self.is_within_cliff_margin(
                sampled.x_mm, sampled.y_mm
            ):
                return False
        return True

    def is_approaching_unknown_frontier(self, pose: Pose2D, lookahead_mm: float = 65.0) -> bool:
        """Indica si frente al robot hay zona aún no mapeada (dispara chequeo visual Capa 4)."""
        ahead = pose.project(lookahead_mm)
        return self.get_cell_state(ahead.x_mm, ahead.y_mm) == "unknown"

    def snapshot(self) -> dict[str, object]:
        """Entrega una representación serializable del mapa 2D para WebSocket/diagnóstico."""
        return {
            "profile_id": self._profile_id,
            "revision": self._revision,
            "cell_size_mm": self.cell_size_mm,
            "cliff_margin_mm": self.cliff_margin_mm,
            "counts": {
                "safe": sum(1 for s in self._cells.values() if s == "safe"),
                "cliff": sum(1 for s in self._cells.values() if s == "cliff"),
                "obstacle": sum(1 for s in self._cells.values() if s == "obstacle"),
            },
            "cells": [
                {"gx": c.gx, "gy": c.gy, "state": state}
                for c, state in sorted(self._cells.items(), key=lambda item: (item[0].gx, item[0].gy))
            ],
        }
