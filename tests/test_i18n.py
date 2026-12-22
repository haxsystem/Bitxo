"""Pruebas de paridad i18n, interpolación y formato numérico (es-419 y en-US)."""

from __future__ import annotations

import string
import unittest

from bitxo.i18n import (
    ALLOWED_LOCALES,
    DEFAULT_LOCALE,
    MissingTranslationError,
    Translator,
    format_number,
    resolve_locale,
)


def _placeholders(template: str) -> set[str]:
    formatter = string.Formatter()
    return {field for _, field, _, _ in formatter.parse(template) if field is not None}


class TestI18n(unittest.TestCase):
    def test_exact_key_parity_and_placeholders(self) -> None:
        translator = Translator(strict=True)
        es = translator.catalog("es-419")
        en = translator.catalog("en-US")

        self.assertEqual(set(es.keys()), set(en.keys()), "Faltan claves en algún locale.")
        self.assertGreater(len(es), 20)

        for key in es:
            self.assertEqual(
                _placeholders(es[key]),
                _placeholders(en[key]),
                f"Placeholders distintos entre es-419 y en-US para la clave '{key}'.",
            )

    def test_strict_mode_rejects_missing_key(self) -> None:
        translator = Translator(locale="en-US", strict=True)
        with self.assertRaises(MissingTranslationError):
            translator.t("clave.que.no.existe")

    def test_locale_allowlist_resolution(self) -> None:
        self.assertEqual(resolve_locale(None), DEFAULT_LOCALE)
        self.assertEqual(resolve_locale("es_CL"), "es-419")
        self.assertEqual(resolve_locale("en_GB"), "en-US")
        self.assertEqual(resolve_locale("fr-FR"), DEFAULT_LOCALE)
        self.assertEqual(ALLOWED_LOCALES, ("es-419", "en-US"))

    def test_spanish_thousands_separator_uses_dot(self) -> None:
        self.assertEqual(format_number(1234, "es-419"), "1.234")
        self.assertEqual(format_number(541081, "es-419"), "541.081")
        self.assertEqual(format_number(12345.67, "es-419", decimals=2), "12.345,67")
        self.assertEqual(format_number(12345.67, "en-US", decimals=2), "12,345.67")


if __name__ == "__main__":
    unittest.main()
