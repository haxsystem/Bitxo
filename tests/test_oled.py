"""Pruebas del motor de expresiones OLED 128x64 -> 128x32."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np

from bitxo.db import Database, OledExpressionRepository
from bitxo.robot import OledExpressionEngine, render_ascii


class TestOledEngine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "oled.db")
        self.db.initialize()
        self.engine = OledExpressionEngine(OledExpressionRepository(self.db))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_all_seeded_expressions_render_valid_128x32_frames(self) -> None:
        names = self.engine.available_expressions()
        self.assertGreaterEqual(len(names), 10)

        rendered: dict[str, np.ndarray] = {}
        for name in names:
            frame = self.engine.render_expression(name)
            self.assertEqual(frame.shape, (32, 128))
            self.assertEqual(frame.dtype, np.uint8)
            self.assertGreater(int(np.count_nonzero(frame)), 50, f"Frame vacío en '{name}'")
            rendered[name] = frame

        # Expresiones irónicas distintas deben producir bitmaps diferenciables.
        self.assertFalse(np.array_equal(rendered["neutral"], rendered["sarcastic"]))
        self.assertFalse(np.array_equal(rendered["sarcastic"], rendered["side_eye"]))
        self.assertFalse(np.array_equal(rendered["suspicious"], rendered["cliff_panic"]))

    def test_transition_and_blink_frame_sequences(self) -> None:
        self.engine.render_expression("neutral")
        transition = self.engine.render_transition("sarcastic", steps=6)
        self.assertEqual(len(transition), 6)
        self.assertEqual(self.engine.current_expression, "sarcastic")
        for frame in transition:
            self.assertEqual(frame.shape, (32, 128))

        blink = self.engine.render_blink()
        self.assertEqual(len(blink), 5)
        # El frame central del parpadeo tiene menos píxeles encendidos que los ojos abiertos.
        open_pixels = int(np.count_nonzero(blink[-1]))
        closed_pixels = int(np.count_nonzero(blink[2]))
        self.assertLess(closed_pixels, open_pixels)

    def test_unknown_expression_raises_key_error(self) -> None:
        with self.assertRaises(KeyError):
            self.engine.render_expression("expresion_inexistente")

    def test_ascii_preview_renders_grid(self) -> None:
        frame = self.engine.render_expression("sarcastic")
        ascii_art = render_ascii(frame)
        self.assertIn("#", ascii_art)
        self.assertIn(".", ascii_art)

    def test_expression_and_blink_caching_invalidates_on_reload(self) -> None:
        f1 = self.engine.render_expression("sarcastic")
        f2 = self.engine.render_expression("sarcastic")
        self.assertIs(f1, f2)
        self.assertFalse(f1.flags.writeable)

        b1 = self.engine.render_blink("sarcastic")
        b2 = self.engine.render_blink("sarcastic")
        self.assertIs(b1[0], b2[0])

        precomputed = self.engine.precompute_all()
        self.assertIn("neutral", precomputed)
        self.assertIs(precomputed["sarcastic"], f1)

        self.engine.reload()
        f3 = self.engine.render_expression("sarcastic")
        self.assertIsNot(f1, f3)
        self.assertTrue(np.array_equal(f1, f3))


if __name__ == "__main__":
    unittest.main()
