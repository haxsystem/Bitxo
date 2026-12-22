"""Cargador y formateador de traducciones para Bitxo (es-419 y en-US)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

LOGGER = logging.getLogger(__name__)

DEFAULT_LOCALE = "es-419"
ALLOWED_LOCALES: tuple[str, ...] = ("es-419", "en-US")

_LOCALE_FILES: dict[str, str] = {
    "es-419": "es_419.json",
    "en-US": "en_US.json",
}

_LOCALES_DIR = Path(__file__).resolve().parent / "locales"


class MissingTranslationError(KeyError):
    """Error lanzado cuando falta una clave i18n en modo estricto."""


def resolve_locale(candidate: str | None) -> str:
    """Resuelve el locale contra la allowlist oficial con es-419 por defecto."""
    if not candidate:
        return DEFAULT_LOCALE
    normalized = candidate.strip().replace("_", "-")
    if normalized in ALLOWED_LOCALES:
        return normalized
    lowered = normalized.lower()
    if lowered.startswith("es"):
        return "es-419"
    if lowered.startswith("en"):
        return "en-US"
    LOGGER.warning(
        "Locale '%s' fuera de allowlist %s; resolviendo a '%s'.",
        candidate,
        ALLOWED_LOCALES,
        DEFAULT_LOCALE,
    )
    return DEFAULT_LOCALE


def format_number(value: int | float, locale: str = DEFAULT_LOCALE, decimals: int | None = None) -> str:
    """Formatea números respetando separador de miles '.' en es-419 y ',' en en-US."""
    active_locale = resolve_locale(locale)
    if decimals is None:
        raw = f"{value:,}" if isinstance(value, int) else f"{value:,.2f}"
    else:
        raw = f"{value:,.{decimals}f}"

    if active_locale == "es-419":
        # En español latinoamericano: punto para miles, coma para decimales.
        return raw.replace(",", "_").replace(".", ",").replace("_", ".")
    return raw


class Translator:
    """Gestor de catálogos i18n con validación estricta opcional."""

    def __init__(self, locale: str = DEFAULT_LOCALE, *, strict: bool = False) -> None:
        self.locale = resolve_locale(locale)
        self.strict = strict
        self._catalogs: dict[str, dict[str, str]] = {
            loc: self._load_catalog(loc) for loc in ALLOWED_LOCALES
        }

    @staticmethod
    def _load_catalog(locale: str) -> dict[str, str]:
        file_path = _LOCALES_DIR / _LOCALE_FILES[locale]
        with file_path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise ValueError(f"Catálogo i18n inválido en {file_path}")
        return {str(k): str(v) for k, v in data.items()}

    def catalog(self, locale: str | None = None) -> dict[str, str]:
        """Devuelve una copia del catálogo del locale indicado."""
        target = resolve_locale(locale or self.locale)
        return dict(self._catalogs[target])

    def t(self, key: str, /, locale: str | None = None, **params: Any) -> str:
        """Traduce una clave con interpolación segura y registro explícito si falta."""
        target = resolve_locale(locale or self.locale)
        template = self._catalogs[target].get(key)
        if template is None:
            if self.strict:
                raise MissingTranslationError(
                    f"Clave i18n faltante '{key}' para locale '{target}'."
                )
            LOGGER.error(
                "Clave i18n faltante '%s' en locale '%s'; usando fallback explícito a '%s'.",
                key,
                target,
                DEFAULT_LOCALE,
            )
            template = self._catalogs[DEFAULT_LOCALE].get(key)
            if template is None:
                raise MissingTranslationError(
                    f"Clave i18n inexistente '{key}' incluso en locale canónico '{DEFAULT_LOCALE}'."
                )

        try:
            return template.format(**params)
        except KeyError as exc:
            raise ValueError(
                f"Parámetro de interpolación faltante {exc} para clave i18n '{key}'."
            ) from exc
