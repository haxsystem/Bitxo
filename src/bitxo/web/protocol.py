"""Contrato versionado WebSocket, validación de ajustes y verificación de token."""

from __future__ import annotations

import hmac
import time
import uuid
from dataclasses import dataclass
from typing import Any

from bitxo.i18n import ALLOWED_LOCALES

PROTOCOL_VERSION = "1.0"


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
    "locale": SettingRule(str, choices=ALLOWED_LOCALES),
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
    """Verifica token en tiempo constante. Si no hay token configurado en LAN local, permite acceso."""
    if not expected_token:
        return True
    if not provided_token:
        return False
    return hmac.compare_digest(expected_token.encode("utf-8"), provided_token.strip().encode("utf-8"))
