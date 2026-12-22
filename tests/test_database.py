"""Pruebas de persistencia SQLite, migraciones idempotentes y repositorios."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from bitxo.db import (
    Database,
    InteractionLogRepository,
    OledExpressionRepository,
    RobotStateRepository,
    SettingsRepository,
    SpatialMapRepository,
    SurfaceProfileRepository,
)


class TestDatabase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "bitxo_test.db"
        self.db = Database(self.db_path)
        self.db.initialize()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_initialize_is_idempotent_and_seeds_defaults(self) -> None:
        # Ejecutar una segunda vez no debe duplicar ni fallar.
        self.db.initialize()

        settings = SettingsRepository(self.db)
        self.assertEqual(settings.get_str("ai.provider"), "gemini")
        self.assertEqual(settings.get_str("ai.model"), "gemini-2.5-flash")
        self.assertEqual(settings.get_str("sign_language.standard"), "LSCh")
        self.assertEqual(settings.get_str("audio.mode"), "all")
        self.assertEqual(settings.get_str("locale"), "es-419")

        oled_repo = OledExpressionRepository(self.db)
        expressions = oled_repo.list_enabled()
        self.assertIn("sarcastic", expressions)
        self.assertIn("cliff_panic", expressions)
        self.assertIn("listening_sign", expressions)

        state = RobotStateRepository(self.db).get()
        self.assertEqual(state.mood, "neutral")

    def test_missing_setting_raises_key_error_without_silent_fallback(self) -> None:
        settings = SettingsRepository(self.db)
        with self.assertRaises(KeyError):
            settings.get("setting.inexistente")

    def test_surface_profile_and_spatial_cells_persistence(self) -> None:
        profiles = SurfaceProfileRepository(self.db)
        p1 = profiles.save_and_activate(
            name="mesa_madera",
            baseline_ir=320.0,
            std_dev_ir=8.5,
            cliff_threshold=198.4,
            min_contrast_ok=True,
            sample_count=30,
        )
        self.assertTrue(p1.is_active)

        spatial = SpatialMapRepository(self.db)
        spatial.upsert_cell(
            profile_id=p1.id, grid_x=2, grid_y=0, cell_size_mm=25.0, state="cliff"
        )
        cells = spatial.load_for_profile(p1.id)
        self.assertEqual(len(cells), 1)
        self.assertEqual(cells[0].state, "cliff")

        # Activar un segundo perfil desactiva el primero atómicamente.
        p2 = profiles.save_and_activate(
            name="mesa_blanca",
            baseline_ir=450.0,
            std_dev_ir=5.0,
            cliff_threshold=279.0,
            min_contrast_ok=True,
            sample_count=35,
        )
        active = profiles.get_active()
        self.assertIsNotNone(active)
        assert active is not None
        self.assertEqual(active.id, p2.id)

    def test_interaction_logs_recording(self) -> None:
        logs = InteractionLogRepository(self.db)
        row_id = logs.record(
            event_type="cliff_reflex",
            source="test",
            summary="Borde detectado",
            payload={"x_mm": 120.0},
        )
        self.assertGreater(row_id, 0)
        recent = logs.recent(limit=5)
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["event_type"], "cliff_reflex")
        self.assertEqual(recent[0]["payload"]["x_mm"], 120.0)

    def test_in_memory_database_persists_across_connections(self) -> None:
        mem_db = Database(":memory:")
        try:
            mem_db.initialize()
            settings = SettingsRepository(mem_db)
            self.assertEqual(settings.get_str("ai.model"), "gemini-2.5-flash")
        finally:
            mem_db.close()


if __name__ == "__main__":
    unittest.main()
