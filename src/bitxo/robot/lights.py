"""Control de los 5 LEDs RGB del lomo de Anki Cozmo 1.0 (estáticos y pulso hardware)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BackpackLightSpec:
    """Especificación de color/pulso hardware para los 5 LEDs RGB del lomo de Cozmo."""

    code: str
    i18n_name_key: str
    on_rgb: tuple[int, int, int]
    off_rgb: tuple[int, int, int] | None = None
    on_frames: int = 0
    off_frames: int = 0
    transition_on_frames: int = 0
    transition_off_frames: int = 0

    @property
    def effective_off_rgb(self) -> tuple[int, int, int]:
        """Para luces estáticas PyCozmo requiere off_color == on_color."""
        return self.off_rgb if self.off_rgb is not None else self.on_rgb

    @property
    def is_pulsing(self) -> bool:
        return (self.on_frames + self.off_frames + self.transition_on_frames + self.transition_off_frames) > 0

    @property
    def hex_color(self) -> str:
        r, g, b = self.on_rgb
        return f"#{r:02x}{g:02x}{b:02x}"


BACKPACK_LIGHT_PRESETS: dict[str, BackpackLightSpec] = {
    "off": BackpackLightSpec("off", "lights.preset.off", (0, 0, 0)),
    "idle_blue": BackpackLightSpec("idle_blue", "lights.preset.idle_blue", (35, 130, 255)),
    "calm_cyan": BackpackLightSpec(
        "calm_cyan",
        "lights.preset.calm_cyan",
        on_rgb=(0, 220, 225),
        off_rgb=(0, 30, 45),
        on_frames=24,
        off_frames=24,
        transition_on_frames=36,
        transition_off_frames=36,
    ),
    "focus_indigo": BackpackLightSpec("focus_indigo", "lights.preset.focus_indigo", (65, 75, 220)),
    "happy_green": BackpackLightSpec("happy_green", "lights.preset.happy_green", (30, 225, 95)),
    "ironic_purple": BackpackLightSpec("ironic_purple", "lights.preset.ironic_purple", (170, 55, 255)),
    "alert_red": BackpackLightSpec(
        "alert_red",
        "lights.preset.alert_red",
        on_rgb=(255, 25, 25),
        off_rgb=(35, 0, 0),
        on_frames=8,
        off_frames=8,
        transition_on_frames=4,
        transition_off_frames=4,
    ),
    "battery_amber": BackpackLightSpec(
        "battery_amber",
        "lights.preset.battery_amber",
        on_rgb=(255, 165, 0),
        off_rgb=(35, 20, 0),
        on_frames=18,
        off_frames=18,
        transition_on_frames=18,
        transition_off_frames=18,
    ),
}


def get_backpack_preset(preset_code: str) -> BackpackLightSpec:
    code = preset_code.strip().lower()
    if code not in BACKPACK_LIGHT_PRESETS:
        raise KeyError(f"Preset de luz RGB desconocido: '{preset_code}'")
    return BACKPACK_LIGHT_PRESETS[code]


def build_custom_light_spec(
    r: int,
    g: int,
    b: int,
    *,
    pulse: bool = False,
) -> BackpackLightSpec:
    cr = max(0, min(255, int(r)))
    cg = max(0, min(255, int(g)))
    cb = max(0, min(255, int(b)))
    if pulse:
        return BackpackLightSpec(
            code="custom",
            i18n_name_key="lights.preset.custom",
            on_rgb=(cr, cg, cb),
            off_rgb=(cr // 8, cg // 8, cb // 8),
            on_frames=18,
            off_frames=18,
            transition_on_frames=24,
            transition_off_frames=24,
        )
    return BackpackLightSpec(
        code="custom",
        i18n_name_key="lights.preset.custom",
        on_rgb=(cr, cg, cb),
    )


def parse_hex_color(hex_str: str) -> tuple[int, int, int]:
    clean = hex_str.strip().lstrip("#")
    if len(clean) != 6:
        raise ValueError(f"Color hexadecimal inválido: '{hex_str}'")
    return int(clean[0:2], 16), int(clean[2:4], 16), int(clean[4:6], 16)
