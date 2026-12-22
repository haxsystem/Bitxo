"""Repositorios de dominio sobre SQLite para configuración, seguridad, mapa y OLED."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from typing import Any

from bitxo.db.database import Database
from bitxo.db.schema import serialize_json


@dataclass(frozen=True)
class SurfaceProfileRecord:
    """Perfil calibrado del sensor infrarrojo para una superficie específica."""

    id: int
    name: str
    baseline_ir: float
    std_dev_ir: float
    cliff_threshold: float
    min_contrast_ok: bool
    sample_count: int
    is_active: bool
    calibrated_at: str


@dataclass(frozen=True)
class SpatialCellRecord:
    """Celda persistida del mapa espacial 2D."""

    profile_id: int
    grid_x: int
    grid_y: int
    cell_size_mm: float
    state: str
    confidence: float


@dataclass(frozen=True)
class OledExpressionRecord:
    """Definición persistente de una expresión OLED."""

    name: str
    description_key: str
    params: dict[str, Any]
    enabled: bool


@dataclass(frozen=True)
class RobotStateRecord:
    """Estado emocional y energético persistente de Bitxo."""

    mood: str
    sarcasm_level: float
    energy_level: float
    boredom_level: float
    last_person_id: int | None
    updated_at: str


class SettingsRepository:
    """Lectura y actualización explícita de parámetros dinámicos con caché en memoria.

    Mantiene SQLite como única fuente de verdad, pero evita abrir conexiones SQLite
    en los bucles de telemetría (33 Hz) y cámara (30 Hz) de la Raspberry Pi 3B.
    """

    def __init__(self, db: Database) -> None:
        self._db = db
        self._lock = threading.RLock()
        self._cache: dict[str, Any] | None = None

    def reload(self) -> dict[str, Any]:
        with self._db.connection() as conn:
            rows = conn.execute("SELECT key, value_json FROM settings ORDER BY key").fetchall()
        loaded = {str(row["key"]): json.loads(row["value_json"]) for row in rows}
        with self._lock:
            self._cache = loaded
            return dict(self._cache)

    def _ensure_loaded(self) -> dict[str, Any]:
        with self._lock:
            if self._cache is not None:
                return self._cache
        self.reload()
        with self._lock:
            assert self._cache is not None
            return self._cache

    def get(self, key: str) -> Any:
        data = self._ensure_loaded()
        with self._lock:
            if key not in data:
                raise KeyError(f"Parámetro de configuración inexistente en BD: '{key}'")
            return data[key]

    def get_float(self, key: str) -> float:
        return float(self.get(key))

    def get_int(self, key: str) -> int:
        return int(self.get(key))

    def get_str(self, key: str) -> str:
        return str(self.get(key))

    def all(self) -> dict[str, Any]:
        data = self._ensure_loaded()
        with self._lock:
            return dict(data)

    def set(self, key: str, value: Any, description: str | None = None) -> None:
        with self._db.connection() as conn:
            existing = conn.execute(
                "SELECT description FROM settings WHERE key = ?",
                (key,),
            ).fetchone()
            final_desc = description or (
                str(existing["description"]) if existing else "Configuración administrable"
            )
            conn.execute(
                """
                INSERT INTO settings (key, value_json, description, updated_at)
                VALUES (?, ?, ?, datetime('now'))
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    description = excluded.description,
                    updated_at = datetime('now')
                """,
                (key, serialize_json(value), final_desc),
            )
        with self._lock:
            if self._cache is not None:
                self._cache[key] = value


class SurfaceProfileRepository:
    """Persistencia de perfiles de calibración del sensor IR por mesa/superficie."""

    def __init__(self, db: Database) -> None:
        self._db = db

    @staticmethod
    def _to_record(row: Any) -> SurfaceProfileRecord:
        return SurfaceProfileRecord(
            id=int(row["id"]),
            name=str(row["name"]),
            baseline_ir=float(row["baseline_ir"]),
            std_dev_ir=float(row["std_dev_ir"]),
            cliff_threshold=float(row["cliff_threshold"]),
            min_contrast_ok=bool(row["min_contrast_ok"]),
            sample_count=int(row["sample_count"]),
            is_active=bool(row["is_active"]),
            calibrated_at=str(row["calibrated_at"]),
        )

    def save_and_activate(
        self,
        *,
        name: str,
        baseline_ir: float,
        std_dev_ir: float,
        cliff_threshold: float,
        min_contrast_ok: bool,
        sample_count: int,
    ) -> SurfaceProfileRecord:
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("El nombre del perfil de superficie no puede estar vacío.")
        with self._db.connection() as conn:
            conn.execute("UPDATE surface_profiles SET is_active = 0")
            conn.execute(
                """
                INSERT INTO surface_profiles (
                    name, baseline_ir, std_dev_ir, cliff_threshold,
                    min_contrast_ok, sample_count, is_active, calibrated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 1, datetime('now'))
                ON CONFLICT(name) DO UPDATE SET
                    baseline_ir = excluded.baseline_ir,
                    std_dev_ir = excluded.std_dev_ir,
                    cliff_threshold = excluded.cliff_threshold,
                    min_contrast_ok = excluded.min_contrast_ok,
                    sample_count = excluded.sample_count,
                    is_active = 1,
                    calibrated_at = datetime('now')
                """,
                (
                    clean_name,
                    baseline_ir,
                    std_dev_ir,
                    cliff_threshold,
                    1 if min_contrast_ok else 0,
                    sample_count,
                ),
            )
            row = conn.execute(
                "SELECT * FROM surface_profiles WHERE name = ?",
                (clean_name,),
            ).fetchone()
        assert row is not None
        return self._to_record(row)

    def get_active(self) -> SurfaceProfileRecord | None:
        with self._db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM surface_profiles WHERE is_active = 1 LIMIT 1"
            ).fetchone()
        return self._to_record(row) if row is not None else None

    def list_all(self) -> list[SurfaceProfileRecord]:
        with self._db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM surface_profiles ORDER BY calibrated_at DESC"
            ).fetchall()
        return [self._to_record(row) for row in rows]


class SpatialMapRepository:
    """Almacenamiento de celdas seguras, bordes y obstáculos por perfil de superficie."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def upsert_cell(
        self,
        *,
        profile_id: int,
        grid_x: int,
        grid_y: int,
        cell_size_mm: float,
        state: str,
        confidence: float = 1.0,
    ) -> None:
        with self._db.connection() as conn:
            conn.execute(
                """
                INSERT INTO spatial_cells (profile_id, grid_x, grid_y, cell_size_mm, state, confidence, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, datetime('now'))
                ON CONFLICT(profile_id, grid_x, grid_y) DO UPDATE SET
                    state = excluded.state,
                    confidence = excluded.confidence,
                    updated_at = datetime('now')
                """,
                (profile_id, grid_x, grid_y, cell_size_mm, state, confidence),
            )

    def load_for_profile(self, profile_id: int) -> list[SpatialCellRecord]:
        with self._db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM spatial_cells WHERE profile_id = ?",
                (profile_id,),
            ).fetchall()
        return [
            SpatialCellRecord(
                profile_id=int(row["profile_id"]),
                grid_x=int(row["grid_x"]),
                grid_y=int(row["grid_y"]),
                cell_size_mm=float(row["cell_size_mm"]),
                state=str(row["state"]),
                confidence=float(row["confidence"]),
            )
            for row in rows
        ]

    def clear_profile(self, profile_id: int) -> None:
        with self._db.connection() as conn:
            conn.execute("DELETE FROM spatial_cells WHERE profile_id = ?", (profile_id,))


class OledExpressionRepository:
    """Acceso a las expresiones OLED administrables en SQLite."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def list_enabled(self) -> dict[str, OledExpressionRecord]:
        with self._db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM oled_expressions WHERE enabled = 1 ORDER BY name"
            ).fetchall()
        return {
            str(row["name"]): OledExpressionRecord(
                name=str(row["name"]),
                description_key=str(row["description_key"]),
                params=json.loads(row["params_json"]),
                enabled=bool(row["enabled"]),
            )
            for row in rows
        }

    def upsert(
        self,
        *,
        name: str,
        description_key: str,
        params: dict[str, Any],
        enabled: bool = True,
    ) -> None:
        with self._db.connection() as conn:
            conn.execute(
                """
                INSERT INTO oled_expressions (name, description_key, params_json, enabled, updated_at)
                VALUES (?, ?, ?, ?, datetime('now'))
                ON CONFLICT(name) DO UPDATE SET
                    description_key = excluded.description_key,
                    params_json = excluded.params_json,
                    enabled = excluded.enabled,
                    updated_at = datetime('now')
                """,
                (name, description_key, serialize_json(params), 1 if enabled else 0),
            )


class RobotStateRepository:
    """Persistencia del estado emocional y energético de Bitxo."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def get(self) -> RobotStateRecord:
        with self._db.connection() as conn:
            row = conn.execute("SELECT * FROM robot_state WHERE id = 1").fetchone()
        if row is None:
            raise RuntimeError("Estado del robot no inicializado; ejecuta Database.initialize().")
        return RobotStateRecord(
            mood=str(row["mood"]),
            sarcasm_level=float(row["sarcasm_level"]),
            energy_level=float(row["energy_level"]),
            boredom_level=float(row["boredom_level"]),
            last_person_id=int(row["last_person_id"]) if row["last_person_id"] is not None else None,
            updated_at=str(row["updated_at"]),
        )

    def update(
        self,
        *,
        mood: str,
        sarcasm_level: float,
        energy_level: float,
        boredom_level: float,
        last_person_id: int | None = None,
    ) -> None:
        with self._db.connection() as conn:
            conn.execute(
                """
                UPDATE robot_state
                SET mood = ?,
                    sarcasm_level = ?,
                    energy_level = ?,
                    boredom_level = ?,
                    last_person_id = ?,
                    updated_at = datetime('now')
                WHERE id = 1
                """,
                (mood, sarcasm_level, energy_level, boredom_level, last_person_id),
            )


class InteractionLogRepository:
    """Bitácora estructurada de eventos, alertas de seguridad e interacciones."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def record(
        self,
        *,
        event_type: str,
        source: str,
        summary: str,
        payload: dict[str, Any] | None = None,
        person_id: int | None = None,
    ) -> int:
        with self._db.connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO interaction_logs (event_type, source, person_id, summary, payload_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (event_type, source, person_id, summary, serialize_json(payload or {})),
            )
            return int(cursor.lastrowid)

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM interaction_logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "event_type": str(row["event_type"]),
                "source": str(row["source"]),
                "person_id": row["person_id"],
                "summary": str(row["summary"]),
                "payload": json.loads(row["payload_json"]),
                "created_at": str(row["created_at"]),
            }
            for row in rows
        ]
