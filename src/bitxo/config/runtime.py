"""Carga de variables de entorno (rutas y secretos) sin hardcodear credenciales."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from bitxo.i18n import DEFAULT_LOCALE, resolve_locale


def _load_dotenv_if_present(env_path: Path) -> None:
    """Carga un archivo .env sin sobrescribir variables ya presentes en el entorno."""
    if not env_path.is_file():
        return
    try:
        from dotenv import load_dotenv

        load_dotenv(dotenv_path=env_path, override=False)
        return
    except ImportError:
        pass

    # Lector minimalista para entornos donde python-dotenv aún no está instalado.
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


@dataclass(frozen=True)
class RuntimeConfig:
    """Parámetros de ejecución provenientes del entorno (sin datos de negocio)."""

    db_path: Path
    locale: str
    log_level: str
    web_host: str
    web_port: int
    access_token: str | None
    gemini_api_key: str | None
    openai_api_key: str | None

    def has_ai_credentials(self, provider: str) -> bool:
        """Indica si existe credencial de entorno para el proveedor solicitado."""
        normalized = provider.strip().lower()
        if normalized == "gemini":
            return bool(self.gemini_api_key)
        if normalized == "openai":
            return bool(self.openai_api_key)
        return False


def load_runtime_config(env_file: Path | None = None) -> RuntimeConfig:
    """Construye la configuración de runtime leyendo .env y variables de entorno."""
    if env_file is not None:
        _load_dotenv_if_present(env_file)
    else:
        _load_dotenv_if_present(Path.cwd() / ".env")

    db_path_raw = os.environ.get("BITXO_DB_PATH", "./data/bitxo.db").strip()
    locale_raw = os.environ.get("BITXO_LOCALE", DEFAULT_LOCALE)
    log_level = os.environ.get("BITXO_LOG_LEVEL", "INFO").strip().upper()
    web_host = os.environ.get("BITXO_WEB_HOST", "0.0.0.0").strip() or "0.0.0.0"
    web_port_raw = os.environ.get("BITXO_WEB_PORT", "8080").strip()
    try:
        web_port = int(web_port_raw)
    except ValueError as exc:
        raise ValueError(f"BITXO_WEB_PORT inválido: '{web_port_raw}'") from exc
    access_token = os.environ.get("BITXO_ACCESS_TOKEN", "").strip() or None
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip() or None
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip() or None

    return RuntimeConfig(
        db_path=Path(db_path_raw).expanduser(),
        locale=resolve_locale(locale_raw),
        log_level=log_level,
        web_host=web_host,
        web_port=web_port,
        access_token=access_token,
        gemini_api_key=gemini_key,
        openai_api_key=openai_key,
    )
