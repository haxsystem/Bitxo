"""Motor de expresiones OLED procedurales para Anki Cozmo 1.0 (128x64 -> 128x32)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np

from bitxo.db.repositories import OledExpressionRecord, OledExpressionRepository

LOGICAL_WIDTH = 128
LOGICAL_HEIGHT = 64
COZMO_DISPLAY_HEIGHT = 32


@dataclass(frozen=True)
class EyeSpec:
    """Parámetros geométricos de un ojo sobre lienzo lógico 128x64."""

    cx: float
    cy: float
    w: float
    h: float
    r: float
    upper_lid: float = 0.0
    lower_lid: float = 0.0
    lid_angle: float = 0.0

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EyeSpec:
        return cls(
            cx=float(data["cx"]),
            cy=float(data["cy"]),
            w=float(data["w"]),
            h=float(data["h"]),
            r=float(data["r"]),
            upper_lid=float(data.get("upper_lid", 0.0)),
            lower_lid=float(data.get("lower_lid", 0.0)),
            lid_angle=float(data.get("lid_angle", 0.0)),
        )


@dataclass(frozen=True)
class FaceSpec:
    """Especificación completa de una expresión OLED."""

    name: str
    description_key: str
    left_eye: EyeSpec
    right_eye: EyeSpec
    overlay: str | None = None

    @classmethod
    def from_record(cls, record: OledExpressionRecord) -> FaceSpec:
        params = record.params
        return cls(
            name=record.name,
            description_key=record.description_key,
            left_eye=EyeSpec.from_dict(params["left_eye"]),
            right_eye=EyeSpec.from_dict(params["right_eye"]),
            overlay=params.get("overlay"),
        )


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _ease_in_out(t: float) -> float:
    clamped = max(0.0, min(1.0, t))
    return clamped * clamped * (3.0 - 2.0 * clamped)


def interpolate_eye(start: EyeSpec, end: EyeSpec, t: float) -> EyeSpec:
    """Interpola suavemente todos los parámetros entre dos geometrías de ojo."""
    e = _ease_in_out(t)
    return EyeSpec(
        cx=_lerp(start.cx, end.cx, e),
        cy=_lerp(start.cy, end.cy, e),
        w=_lerp(start.w, end.w, e),
        h=_lerp(start.h, end.h, e),
        r=_lerp(start.r, end.r, e),
        upper_lid=_lerp(start.upper_lid, end.upper_lid, e),
        lower_lid=_lerp(start.lower_lid, end.lower_lid, e),
        lid_angle=_lerp(start.lid_angle, end.lid_angle, e),
    )


def downsample_for_cozmo(frame_128x64: np.ndarray) -> np.ndarray:
    """Submuestrea el lienzo lógico 128x64 a 128x32 (líneas pares) requerido por Cozmo."""
    if frame_128x64.shape != (LOGICAL_HEIGHT, LOGICAL_WIDTH):
        raise ValueError(
            f"Se esperaba matriz ({LOGICAL_HEIGHT}, {LOGICAL_WIDTH}), recibido {frame_128x64.shape}."
        )
    return np.ascontiguousarray(frame_128x64[::2, :], dtype=np.uint8)


def frame_to_pil_image(frame_128x32: np.ndarray) -> Any:
    """Convierte un frame 128x32 a PIL.Image monocromático ('1') para pycozmo.display_image."""
    if frame_128x32.shape != (COZMO_DISPLAY_HEIGHT, LOGICAL_WIDTH):
        raise ValueError(
            f"Se esperaba frame ({COZMO_DISPLAY_HEIGHT}, {LOGICAL_WIDTH}), recibido {frame_128x32.shape}."
        )
    try:
        from PIL import Image
    except ImportError as exc:
        raise ImportError(
            "Pillow no está instalado. Instálalo con 'pip install pillow' para enviar frames a Cozmo."
        ) from exc
    return Image.fromarray(frame_128x32, mode="L").convert("1")


def render_ascii(frame_128x32: np.ndarray, *, scale_x: int = 2, scale_y: int = 2) -> str:
    """Genera una vista previa ASCII compacta de un frame OLED para diagnóstico en terminal."""
    sampled = frame_128x32[:: max(1, scale_y), :: max(1, scale_x)]
    lines = ["".join("#" if px > 0 else "." for px in row) for row in sampled]
    return "\n".join(lines)


class OledExpressionEngine:
    """Renderizador vectorial NumPy de expresiones OLED cargadas desde SQLite."""

    def __init__(self, repository: OledExpressionRepository) -> None:
        self._repo = repository
        self._specs: dict[str, FaceSpec] = {}
        self._frame_cache: dict[str, np.ndarray] = {}
        self._blink_cache: dict[str, tuple[np.ndarray, ...]] = {}
        self._current_name: str = "neutral"
        self._grid_y, self._grid_x = np.mgrid[0:LOGICAL_HEIGHT, 0:LOGICAL_WIDTH]
        self.reload()

    def reload(self) -> None:
        """Recarga el catálogo de expresiones habilitadas desde SQLite."""
        records = self._repo.list_enabled()
        self._specs = {name: FaceSpec.from_record(rec) for name, rec in records.items()}
        self._frame_cache.clear()
        self._blink_cache.clear()
        if not self._specs:
            raise RuntimeError("No hay expresiones OLED habilitadas en la base de datos.")
        if self._current_name not in self._specs:
            self._current_name = next(iter(self._specs))

    @property
    def current_expression(self) -> str:
        return self._current_name

    def available_expressions(self) -> list[str]:
        return sorted(self._specs.keys())

    def get_spec(self, name: str) -> FaceSpec:
        if name not in self._specs:
            raise KeyError(f"Expresión OLED desconocida o deshabilitada: '{name}'")
        return self._specs[name]

    def _draw_eye(self, canvas: np.ndarray, eye: EyeSpec) -> None:
        half_w = max(1.0, eye.w / 2.0)
        half_h = max(1.0, eye.h / 2.0)
        radius = max(0.0, min(eye.r, half_w, half_h))

        dx = np.abs(self._grid_x - eye.cx) - (half_w - radius)
        dy = np.abs(self._grid_y - eye.cy) - (half_h - radius)
        outside_dist = np.hypot(np.maximum(dx, 0.0), np.maximum(dy, 0.0))
        inside_mask = outside_dist <= radius

        # Párpados superior e inferior con ángulo configurable (clave para sarcasmo y sospecha).
        slope = math.tan(math.radians(max(-35.0, min(35.0, eye.lid_angle))))
        rel_x = self._grid_x - eye.cx

        if eye.upper_lid > 0.0:
            upper_cut_y = (eye.cy - half_h) + (eye.h * max(0.0, min(1.0, eye.upper_lid))) + rel_x * slope
            inside_mask &= self._grid_y >= upper_cut_y

        if eye.lower_lid > 0.0:
            lower_cut_y = (eye.cy + half_h) - (eye.h * max(0.0, min(1.0, eye.lower_lid))) - rel_x * slope
            inside_mask &= self._grid_y <= lower_cut_y

        canvas[inside_mask] = 255

    def _draw_overlay(self, canvas: np.ndarray, overlay: str | None) -> None:
        if not overlay:
            return
        if overlay == "alert":
            # Signo de exclamación central entre los ojos.
            canvas[12:38, 61:67] = 255
            canvas[44:52, 61:67] = 255
        elif overlay == "low_battery":
            # Ícono de batería vacía centrado en la parte superior.
            canvas[4:16, 48:78] = 255
            canvas[6:14, 50:76] = 0
            canvas[7:13, 78:82] = 255
            canvas[7:13, 52:56] = 255
        elif overlay == "dots":
            # Tres puntos de pensamiento en zona inferior.
            for x0 in (50, 62, 74):
                canvas[52:58, x0 : x0 + 4] = 255
        elif overlay == "sign_frame":
            # Esquinas tipo visor de cámara indicando escucha de señas LSCh (2 filas efectivas en 128x32).
            canvas[0:4, 2:14] = 255
            canvas[0:14, 2:4] = 255
            canvas[0:4, 114:126] = 255
            canvas[0:14, 124:126] = 255
            canvas[60:64, 2:14] = 255
            canvas[50:64, 2:4] = 255
            canvas[60:64, 114:126] = 255
            canvas[50:64, 124:126] = 255
        elif overlay == "zzz":
            # Pequeña 'Z' superior derecha.
            canvas[6:8, 108:120] = 255
            canvas[16:18, 108:120] = 255
            for idx in range(10):
                y = 7 + idx
                x = 118 - idx
                canvas[y : y + 2, x : x + 2] = 255

    def render_logical(self, spec: FaceSpec) -> np.ndarray:
        """Renderiza una FaceSpec al lienzo lógico 128x64."""
        canvas = np.zeros((LOGICAL_HEIGHT, LOGICAL_WIDTH), dtype=np.uint8)
        self._draw_eye(canvas, spec.left_eye)
        self._draw_eye(canvas, spec.right_eye)
        self._draw_overlay(canvas, spec.overlay)
        return canvas

    def render_expression(self, name: str) -> np.ndarray:
        """Renderiza (o reutiliza en caché) una expresión 128x32 lista para Cozmo."""
        spec = self.get_spec(name)
        self._current_name = name
        cached = self._frame_cache.get(name)
        if cached is not None:
            return cached
        frame = downsample_for_cozmo(self.render_logical(spec))
        frame.setflags(write=False)
        self._frame_cache[name] = frame
        return frame

    def precompute_all(self) -> dict[str, np.ndarray]:
        """Precalcula en memoria los frames 128x32 de todas las expresiones habilitadas."""
        frames: dict[str, np.ndarray] = {}
        for name, spec in self._specs.items():
            cached = self._frame_cache.get(name)
            if cached is None:
                cached = downsample_for_cozmo(self.render_logical(spec))
                cached.setflags(write=False)
                self._frame_cache[name] = cached
            frames[name] = cached
        return frames

    def render_transition(self, target_name: str, *, steps: int = 8) -> list[np.ndarray]:
        """Genera una secuencia de frames 128x32 interpolados entre la expresión actual y la meta."""
        start_spec = self.get_spec(self._current_name)
        end_spec = self.get_spec(target_name)
        total_steps = max(1, steps)
        frames: list[np.ndarray] = []

        for idx in range(1, total_steps + 1):
            t = idx / total_steps
            mid_spec = FaceSpec(
                name=target_name,
                description_key=end_spec.description_key,
                left_eye=interpolate_eye(start_spec.left_eye, end_spec.left_eye, t),
                right_eye=interpolate_eye(start_spec.right_eye, end_spec.right_eye, t),
                overlay=end_spec.overlay if t >= 0.7 else start_spec.overlay,
            )
            frames.append(downsample_for_cozmo(self.render_logical(mid_spec)))

        self._current_name = target_name
        return frames

    def render_blink(self, base_name: str | None = None) -> list[np.ndarray]:
        """Genera (o reutiliza en caché) un parpadeo natural de 5 frames sobre la expresión."""
        target_name = base_name or self._current_name
        spec = self.get_spec(target_name)
        cached = self._blink_cache.get(target_name)
        if cached is not None:
            return list(cached)
        blink_ratios = (0.45, 0.95, 0.95, 0.45, 0.0)
        frames: list[np.ndarray] = []
        for extra_lid in blink_ratios:
            l_eye = EyeSpec(
                cx=spec.left_eye.cx,
                cy=spec.left_eye.cy,
                w=spec.left_eye.w,
                h=spec.left_eye.h,
                r=spec.left_eye.r,
                upper_lid=max(spec.left_eye.upper_lid, extra_lid),
                lower_lid=spec.left_eye.lower_lid,
                lid_angle=spec.left_eye.lid_angle,
            )
            r_eye = EyeSpec(
                cx=spec.right_eye.cx,
                cy=spec.right_eye.cy,
                w=spec.right_eye.w,
                h=spec.right_eye.h,
                r=spec.right_eye.r,
                upper_lid=max(spec.right_eye.upper_lid, extra_lid),
                lower_lid=spec.right_eye.lower_lid,
                lid_angle=spec.right_eye.lid_angle,
            )
            temp_spec = FaceSpec(
                name=spec.name,
                description_key=spec.description_key,
                left_eye=l_eye,
                right_eye=r_eye,
                overlay=spec.overlay,
            )
            frame = downsample_for_cozmo(self.render_logical(temp_spec))
            frame.setflags(write=False)
            frames.append(frame)
        self._blink_cache[target_name] = tuple(frames)
        return frames
