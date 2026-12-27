"""Guardián anticaídas de 4 capas para Anki Cozmo 1.0.

Capas implementadas:
1. Calibración adaptativa de superficie IR (rechaza explícitamente mesas oscuras/vidrio sin contraste).
2. Freno reflejo prioritario + retroceso recto seguro sin giro al detectar abismo.
3. Validación preventiva con mapa 2D, geocerca virtual y prohibición de retroceso a ciegas.
4. Señal de inspección visual cuando se acerca a zona desconocida.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass
from enum import Enum

from bitxo.db.repositories import (
    SettingsRepository,
    SurfaceProfileRecord,
    SurfaceProfileRepository,
)
from bitxo.robot.spatial_map import SpatialGuardMap
from bitxo.robot.telemetry import Pose2D, RobotTelemetry


class SafetyVerdict(str, Enum):
    ALLOW = "allow"
    CLAMPED_ALLOW = "clamped_allow"
    BLOCKED = "blocked"


class ReflexActionType(str, Enum):
    NONE = "none"
    STOP_AND_RETREAT = "stop_and_retreat"
    STOP_PICKED_UP = "stop_picked_up"
    REQUEST_VISUAL_CHECK = "request_visual_check"


@dataclass(frozen=True)
class CalibrationOutcome:
    """Resultado explícito de la calibración de superficie IR."""

    profile: SurfaceProfileRecord
    usable: bool
    reason_key: str
    reason_params: dict[str, object]


@dataclass(frozen=True)
class ReflexDirective:
    """Orden inmediata producida por la Capa 2 al procesar telemetría en vivo."""

    action: ReflexActionType
    reason_key: str | None = None
    reason_params: dict[str, object] | None = None
    retreat_speed_mmps: float = 0.0
    retreat_duration_s: float = 0.0
    cliff_pose: Pose2D | None = None


@dataclass(frozen=True)
class DriveValidation:
    """Decisión de la Capa 3 antes de enviar velocidades a las orugas."""

    verdict: SafetyVerdict
    lwheel_speed_mmps: float
    rwheel_speed_mmps: float
    reason_key: str | None = None
    reason_params: dict[str, object] | None = None


class CliffSafetyGuardian:
    """Motor de seguridad física anticaídas respaldado por configuración en SQLite."""

    MIN_CALIBRATION_SAMPLES = 10

    def __init__(
        self,
        *,
        settings: SettingsRepository,
        surface_profiles: SurfaceProfileRepository,
        spatial_map: SpatialGuardMap,
    ) -> None:
        self._settings = settings
        self._profiles = surface_profiles
        self.spatial_map = spatial_map

        self._active_profile: SurfaceProfileRecord | None = surface_profiles.get_active()
        if self._active_profile is not None:
            self.spatial_map.bind_profile(self._active_profile.id, load_existing=True)

        self._emergency_latched: bool = False
        self._is_picked_up: bool = False
        self._consecutive_cliff_hits: int = 0
        self._stable_surface_hits: int = 0
        self._last_pose: Pose2D = Pose2D()

    @property
    def active_profile(self) -> SurfaceProfileRecord | None:
        return self._active_profile

    @property
    def emergency_latched(self) -> bool:
        return self._emergency_latched

    @property
    def is_picked_up(self) -> bool:
        return self._is_picked_up

    def clear_emergency(self) -> None:
        """Libera el estado de emergencia tras completar recuperación o confirmación."""
        self._emergency_latched = False
        self._consecutive_cliff_hits = 0
        self._stable_surface_hits = 0

    def reset_session_map(self) -> None:
        """Reinicia celdas de odometría de sesiones previas manteniendo la calibración IR.

        Cozmo 1.0 reinicia su origen de odometría a (0, 0) en cada arranque; limpiar
        el mapa espacial al conectar evita abismos fantasma de sesiones anteriores.
        """
        self.spatial_map.clear()
        self.clear_emergency()

    def matches_active_surface(
        self,
        cliff_raw: float,
        *,
        tolerance: float = 0.28,
    ) -> bool:
        """Valida si la lectura IR actual corresponde al perfil calibrado activo (sin abrir panel)."""
        profile = self._active_profile
        if profile is None or not profile.min_contrast_ok or profile.baseline_ir <= 0:
            return False
        if cliff_raw <= profile.cliff_threshold * 1.2:
            return False
        rel_diff = abs(float(cliff_raw) - profile.baseline_ir) / profile.baseline_ir
        return rel_diff <= max(0.05, min(0.60, float(tolerance)))

    def calibrate_surface(self, profile_name: str, ir_samples: list[float]) -> CalibrationOutcome:
        """Capa 1: calibra umbral adaptativo de abismo para la mesa actual."""
        valid = [float(v) for v in ir_samples if v >= 0]
        if len(valid) < self.MIN_CALIBRATION_SAMPLES:
            raise ValueError(
                f"Se requieren al menos {self.MIN_CALIBRATION_SAMPLES} muestras válidas de IR."
            )

        baseline = statistics.fmean(valid)
        std_dev = statistics.pstdev(valid) if len(valid) > 1 else 0.0

        drop_ratio = self._settings.get_float("safety.cliff_drop_ratio")
        min_baseline = self._settings.get_float("safety.cliff_min_baseline_ir")
        min_drop_delta = self._settings.get_float("safety.cliff_min_drop_delta")

        # Umbral adaptativo: mínimo entre proporción de caída y (media - 4 desviaciones estándar).
        ratio_threshold = baseline * drop_ratio
        sigma_threshold = max(0.0, baseline - max(min_drop_delta, 4.0 * std_dev))
        threshold = round(min(ratio_threshold, sigma_threshold), 2)

        contrast_margin = baseline - threshold
        usable = baseline >= min_baseline and contrast_margin >= min_drop_delta

        record = self._profiles.save_and_activate(
            name=profile_name,
            baseline_ir=round(baseline, 2),
            std_dev_ir=round(std_dev, 2),
            cliff_threshold=threshold,
            min_contrast_ok=usable,
            sample_count=len(valid),
        )
        self._active_profile = record
        self.spatial_map.bind_profile(record.id, load_existing=True)
        self.clear_emergency()

        if not usable:
            return CalibrationOutcome(
                profile=record,
                usable=False,
                reason_key="safety.calibration.low_contrast",
                reason_params={
                    "profile": record.name,
                    "baseline": record.baseline_ir,
                    "threshold": record.cliff_threshold,
                },
            )

        return CalibrationOutcome(
            profile=record,
            usable=True,
            reason_key="safety.calibration.success",
            reason_params={
                "profile": record.name,
                "baseline": record.baseline_ir,
                "std_dev": record.std_dev_ir,
                "threshold": record.cliff_threshold,
            },
        )

    def process_telemetry(self, telemetry: RobotTelemetry) -> ReflexDirective:
        """Capa 2 y Capa 4: evalúa cada paquete RobotState (~30 Hz) en tiempo real.

        Nota de hardware Cozmo 1.0: el acelerómetro (IMU) está montado dentro de la
        CABEZA móvil. Inclinar la cabeza a +40° reduce accel_z por trigonometría, por lo
        que la detección de levantamiento usa exclusivamente los flags del firmware
        (IS_PICKED_UP / IS_FALLING) que ya compensan el ángulo de la cabeza.
        """
        self._last_pose = telemetry.pose

        # Disparo por flanco ascendente (una sola vez al levantarse, nunca 33 veces/s).
        lifted_now = telemetry.is_picked_up_flag or telemetry.is_falling_flag
        if lifted_now:
            was_picked_up = self._is_picked_up
            self._is_picked_up = True
            if not was_picked_up:
                return ReflexDirective(
                    action=ReflexActionType.STOP_PICKED_UP,
                    reason_key="safety.picked_up",
                    reason_params={},
                )
            return ReflexDirective(action=ReflexActionType.NONE)
        if self._is_picked_up:
            # Mientras siga viendo vacío en el sensor de abismo, sigue en el aire:
            # nunca disparar STOP_AND_RETREAT ni luz roja al levantarlo/bajarlo.
            still_in_air = telemetry.is_cliff_detected_flag or (
                self._active_profile is not None
                and self._active_profile.min_contrast_ok
                and telemetry.cliff_raw <= self._active_profile.cliff_threshold
            )
            if still_in_air and not telemetry.is_on_charger:
                return ReflexDirective(action=ReflexActionType.NONE)
            # Ya apoyado sobre superficie sólida o base: limpiamos odometría vieja conservando el perfil IR.
            self._is_picked_up = False
            self._consecutive_cliff_hits = 0
            self.reset_session_map()

        if self._active_profile is None or not self._active_profile.min_contrast_ok:
            return ReflexDirective(action=ReflexActionType.NONE)

        threshold = self._active_profile.cliff_threshold
        if telemetry.is_cliff_detected_flag or telemetry.cliff_raw <= threshold:
            self._consecutive_cliff_hits += 1
            self._stable_surface_hits = 0
            # Si ya estamos en emergencia latcheada, no repetir el retroceso en bucle.
            if self._emergency_latched:
                return ReflexDirective(action=ReflexActionType.NONE)
            # Disparo inmediato por flag de firmware, lectura severa (<85% umbral) o 2 hits seguidos.
            severe = telemetry.is_cliff_detected_flag or telemetry.cliff_raw <= threshold * 0.85
            if severe or self._consecutive_cliff_hits >= 2:
                self._emergency_latched = True
                cliff_pose = self.spatial_map.mark_cliff_ahead(telemetry.pose)
                return ReflexDirective(
                    action=ReflexActionType.STOP_AND_RETREAT,
                    reason_key="safety.cliff.detected",
                    reason_params={
                        "raw_value": round(telemetry.cliff_raw, 1),
                        "threshold": threshold,
                    },
                    retreat_speed_mmps=self._settings.get_float("safety.retreat_speed_mmps"),
                    retreat_duration_s=self._settings.get_float("safety.retreat_duration_s"),
                    cliff_pose=cliff_pose,
                )
            return ReflexDirective(action=ReflexActionType.NONE)

        # Lectura estable sobre la mesa: marcamos celda como superficie segura.
        self._consecutive_cliff_hits = 0
        if self._emergency_latched and telemetry.cliff_raw >= threshold * 1.15:
            # Tras retroceder a superficie sólida estable (~0,3 s), libera el bloqueo temporal
            # manteniendo el borde y su geocerca de 70 mm activos en el mapa 2D.
            self._stable_surface_hits += 1
            if self._stable_surface_hits >= 10:
                self._emergency_latched = False
                self._stable_surface_hits = 0
        else:
            self._stable_surface_hits = 0

        self.spatial_map.mark_robot_footprint_safe(telemetry.pose)

        # Capa 4: si avanza hacia una zona aún desconocida, sugiere inspección visual con cámara.
        moving_forward = telemetry.lwheel_speed_mmps > 5.0 and telemetry.rwheel_speed_mmps > 5.0
        if moving_forward and self.spatial_map.is_approaching_unknown_frontier(telemetry.pose):
            return ReflexDirective(action=ReflexActionType.REQUEST_VISUAL_CHECK)

        return ReflexDirective(action=ReflexActionType.NONE)

    def validate_drive_command(
        self,
        *,
        lwheel_speed_mmps: float,
        rwheel_speed_mmps: float,
        duration_s: float,
        pose: Pose2D | None = None,
        allow_emergency_retreat: bool = False,
    ) -> DriveValidation:
        """Capa 3: valida todo comando de tracción antes de enviarlo a los motores."""
        current_pose = pose or self._last_pose

        if self._is_picked_up:
            return DriveValidation(
                verdict=SafetyVerdict.BLOCKED,
                lwheel_speed_mmps=0.0,
                rwheel_speed_mmps=0.0,
                reason_key="safety.picked_up",
                reason_params={},
            )

        # Un retroceso recto controlado emitido por el reflejo de emergencia se autoriza con tope.
        if allow_emergency_retreat:
            retreat_max = self._settings.get_float("safety.retreat_speed_mmps")
            safe_l = max(-retreat_max, min(0.0, lwheel_speed_mmps))
            safe_r = max(-retreat_max, min(0.0, rwheel_speed_mmps))
            return DriveValidation(
                verdict=SafetyVerdict.ALLOW,
                lwheel_speed_mmps=safe_l,
                rwheel_speed_mmps=safe_r,
            )

        if self._active_profile is None or not self._active_profile.min_contrast_ok:
            return DriveValidation(
                verdict=SafetyVerdict.BLOCKED,
                lwheel_speed_mmps=0.0,
                rwheel_speed_mmps=0.0,
                reason_key="safety.not_calibrated",
                reason_params={},
            )

        if self._emergency_latched:
            # Permite girar en el sitio (velocidad lineal ~0) para alejarse del borde,
            # pero bloquea avanzar/retroceder mientras la emergencia siga activa.
            is_in_place_turn = (
                abs(lwheel_speed_mmps + rwheel_speed_mmps) < 1e-3
                and abs(lwheel_speed_mmps) > 0.0
            )
            if not is_in_place_turn:
                return DriveValidation(
                    verdict=SafetyVerdict.BLOCKED,
                    lwheel_speed_mmps=0.0,
                    rwheel_speed_mmps=0.0,
                    reason_key="safety.emergency_active",
                    reason_params={},
                )

        max_speed = self._settings.get_float("safety.max_drive_speed_mmps")
        clamped_l = max(-max_speed, min(max_speed, lwheel_speed_mmps))
        clamped_r = max(-max_speed, min(max_speed, rwheel_speed_mmps))
        was_clamped = (clamped_l != lwheel_speed_mmps) or (clamped_r != rwheel_speed_mmps)

        linear_speed = (clamped_l + clamped_r) / 2.0
        effective_duration = max(0.1, duration_s)
        projected_distance = linear_speed * effective_duration

        # Regla crítica: prohibir retroceso hacia celdas no validadas como seguras.
        if projected_distance < -5.0:
            reverse_dist = abs(projected_distance)
            if not self.spatial_map.is_reverse_path_validated_safe(current_pose, reverse_dist):
                rear_point = current_pose.project(-reverse_dist)
                return DriveValidation(
                    verdict=SafetyVerdict.BLOCKED,
                    lwheel_speed_mmps=0.0,
                    rwheel_speed_mmps=0.0,
                    reason_key="safety.reverse_blind_blocked",
                    reason_params={
                        "x_mm": round(rear_point.x_mm, 1),
                        "y_mm": round(rear_point.y_mm, 1),
                    },
                )

        # Geocerca virtual alrededor de bordes de abismo registrados.
        if projected_distance > 0.0 and not self.spatial_map.is_path_clear_of_cliffs(
            current_pose, projected_distance
        ):
            return DriveValidation(
                verdict=SafetyVerdict.BLOCKED,
                lwheel_speed_mmps=0.0,
                rwheel_speed_mmps=0.0,
                reason_key="safety.geofence_blocked",
                reason_params={"margin_mm": self.spatial_map.cliff_margin_mm},
            )

        if was_clamped:
            return DriveValidation(
                verdict=SafetyVerdict.CLAMPED_ALLOW,
                lwheel_speed_mmps=clamped_l,
                rwheel_speed_mmps=clamped_r,
                reason_key="safety.speed_clamped",
                reason_params={"max_speed": max_speed},
            )

        return DriveValidation(
            verdict=SafetyVerdict.ALLOW,
            lwheel_speed_mmps=clamped_l,
            rwheel_speed_mmps=clamped_r,
        )
