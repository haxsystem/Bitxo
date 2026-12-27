"""Contrato versionado WebSocket, matriz ACL de comandos, validación de ajustes y Origin."""

from __future__ import annotations

import hmac
import time
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from bitxo.i18n import ALLOWED_LOCALES
from bitxo.robot.lights import BACKPACK_LIGHT_PRESETS

PROTOCOL_VERSION = "1.0"
SESSION_COOKIE_NAME = "bitxo_session"


@dataclass(frozen=True)
class SettingRule:
    """Regla de tipo y rango para parámetros editables desde el panel web."""

    value_type: type
    min_value: float | None = None
    max_value: float | None = None
    choices: tuple[str, ...] | None = None


# Allowlist explícita de configuración editable desde el panel web.
EDITABLE_SETTINGS_SPEC: dict[str, SettingRule] = {
    "safety.max_drive_speed_mmps": SettingRule(float, min_value=15.0, max_value=80.0),
    "safety.cliff_margin_mm": SettingRule(float, min_value=30.0, max_value=180.0),
    "camera.stream_max_fps": SettingRule(int, min_value=1, max_value=15),
    "camera.jpeg_quality": SettingRule(int, min_value=30, max_value=90),
    "camera.auto_ir_light_threshold": SettingRule(float, min_value=10.0, max_value=140.0),
    "web.telemetry_hz": SettingRule(float, min_value=1.0, max_value=15.0),
    "oled.interactive_transition_steps": SettingRule(int, min_value=1, max_value=6),
    "audio.volume": SettingRule(int, min_value=0, max_value=100),
    "audio.mode": SettingRule(str, choices=("silent", "sfx", "tts", "all")),
    "lights.backpack_preset": SettingRule(str, choices=tuple(BACKPACK_LIGHT_PRESETS.keys())),
    "autonomy.mode": SettingRule(str, choices=("companion", "focus", "play", "manual_only")),
    "autonomy.manual_override_cooldown_s": SettingRule(float, min_value=5.0, max_value=120.0),
    "autonomy.desk_fatigue_nudge_min": SettingRule(float, min_value=5.0, max_value=180.0),
    "autonomy.motion_threshold": SettingRule(float, min_value=2.0, max_value=40.0),
    "autonomy.allow_safe_movement": SettingRule(bool),
    "autonomy.auto_connect_enabled": SettingRule(bool),
    "autonomy.await_signal_timeout_s": SettingRule(float, min_value=0.0, max_value=60.0),
    "autonomy.auto_transitions_enabled": SettingRule(bool),
    "autonomy.focus_block_min": SettingRule(float, min_value=5.0, max_value=180.0),
    "autonomy.play_max_min": SettingRule(float, min_value=1.0, max_value=30.0),
    "autonomy.explore_enabled": SettingRule(bool),
    "autonomy.explore_max_radius_mm": SettingRule(float, min_value=80.0, max_value=600.0),
    "signals.enabled": SettingRule(bool),
    "locale": SettingRule(str, choices=ALLOWED_LOCALES),
}

# Matriz ACL de comandos WebSocket (denegación por defecto si el comando no figura aquí).
WS_COMMAND_PERMISSIONS: dict[str, str] = {
    "ping": "panel:view",
    "request_snapshot": "panel:view",
    "set_locale": "panel:view",
    "robot_connect": "robot:control",
    "robot_disconnect": "robot:control",
    "drive_step": "robot:control",
    "drive_start": "robot:control",
    "drive_stop": "robot:control",
    "set_head": "robot:control",
    "set_lift": "robot:control",
    "set_ir_light": "robot:control",
    "set_camera": "robot:control",
    "set_expression": "robot:control",
    "blink": "robot:control",
    "calibrate_surface": "robot:calibrate",
    "clear_map": "robot:calibrate",
    "clear_emergency": "robot:calibrate",
    "set_audio_volume": "audio:manage",
    "set_audio_mode": "audio:manage",
    "play_sfx": "audio:manage",
    "speak_tts": "audio:manage",
    "set_backpack_preset": "lights:manage",
    "set_backpack_rgb": "lights:manage",
    "set_autonomy_mode": "autonomy:manage",
    "set_autonomy_enabled": "autonomy:manage",
    "autonomy_release_manual": "autonomy:manage",
    "autonomy_feedback": "autonomy:manage",
    "autonomy_trigger_nudge": "autonomy:manage",
    "start_routine": "autonomy:manage",
    "update_setting": "settings:manage",
}


def build_envelope(event_type: str, seq: int, payload: dict[str, Any]) -> dict[str, Any]:
    """Construye un mensaje WebSocket versionado y trazable."""
    return {
        "version": PROTOCOL_VERSION,
        "event_id": uuid.uuid4().hex[:12],
        "seq": int(seq),
        "type": str(event_type),
        "timestamp_ms": int(time.time() * 1000),
        "payload": payload,
    }


def validate_editable_setting(key: str, raw_value: Any) -> Any:
    """Valida que el parámetro esté en la allowlist y respete su tipo/rango."""
    if key not in EDITABLE_SETTINGS_SPEC:
        raise PermissionError(f"Setting '{key}' fuera de allowlist.")

    rule = EDITABLE_SETTINGS_SPEC[key]
    if rule.value_type is str:
        val = str(raw_value).strip()
        if rule.choices is not None and val not in rule.choices:
            raise ValueError(f"Valor '{val}' inválido para '{key}'. Permitidos: {rule.choices}")
        return val

    if rule.value_type is bool:
        if isinstance(raw_value, bool):
            return raw_value
        if isinstance(raw_value, (int, float)):
            return bool(raw_value)
        lowered = str(raw_value).strip().lower()
        if lowered in ("true", "1", "yes", "on"):
            return True
        if lowered in ("false", "0", "no", "off"):
            return False
        raise ValueError(f"Valor booleano inválido '{raw_value}' para '{key}'.")

    if rule.value_type is int:
        val_num = int(raw_value)
    elif rule.value_type is float:
        val_num = float(raw_value)
    else:
        raise ValueError(f"Tipo no soportado para '{key}'.")

    if rule.min_value is not None and val_num < rule.min_value:
        raise ValueError(f"Valor {val_num} menor que el mínimo {rule.min_value} para '{key}'.")
    if rule.max_value is not None and val_num > rule.max_value:
        raise ValueError(f"Valor {val_num} mayor que el máximo {rule.max_value} para '{key}'.")
    return val_num


def verify_access_token(expected_token: str | None, provided_token: str | None) -> bool:
    """Verifica token explícito en tiempo constante con denegación por defecto."""
    if not expected_token or not provided_token:
        return False
    return hmac.compare_digest(expected_token.encode("utf-8"), provided_token.strip().encode("utf-8"))


def is_origin_allowed(
    origin: str | None,
    request_host: str | None,
    extra_allowed_origins: list[str] | tuple[str, ...] = (),
) -> bool:
    """Valida la cabecera Origin en WebSocket contra el host actual o allowlist configurada."""
    if not origin:
        return True
    parsed = urlparse(origin.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    origin_norm = f"{parsed.scheme}://{parsed.netloc}".lower()
    if request_host and parsed.netloc.lower() == request_host.strip().lower():
        return True
    for allowed in extra_allowed_origins:
        if origin_norm == str(allowed).strip().rstrip("/").lower():
            return True
    return False
