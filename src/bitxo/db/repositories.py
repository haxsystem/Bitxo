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


@dataclass(frozen=True)
class AutonomyStateRecord:
    """Estado homeostático y operativo persistente del motor autónomo."""

    enabled: bool
    mode: str
    energy: float
    curiosity: float
    boredom: float
    affinity: float
    desk_fatigue_min: float
    total_episodes: int
    helped_count: int
    updated_at: str


@dataclass(frozen=True)
class BehaviorEpisodeRecord:
    """Episodio de comportamiento autónomo y feedback del usuario."""

    id: int
    episode_type: str
    behavior_code: str
    layer: str
    mode: str
    trigger_reason: str
    summary_key: str
    summary_params: dict[str, Any]
    context: dict[str, Any]
    outcome: str
    user_feedback: str | None
    reward_score: float | None
    duration_ms: int
    started_at: str
    ended_at: str | None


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


class AutonomyStateRepository:
    """Persistencia del estado del compañero autónomo (fila única id=1)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def get(self) -> AutonomyStateRecord:
        with self._db.connection() as conn:
            row = conn.execute("SELECT * FROM autonomy_state WHERE id = 1").fetchone()
        if row is None:
            raise RuntimeError("Estado autónomo no inicializado; ejecuta Database.initialize().")
        return AutonomyStateRecord(
            enabled=bool(row["enabled"]),
            mode=str(row["mode"]),
            energy=float(row["energy"]),
            curiosity=float(row["curiosity"]),
            boredom=float(row["boredom"]),
            affinity=float(row["affinity"]),
            desk_fatigue_min=float(row["desk_fatigue_min"]),
            total_episodes=int(row["total_episodes"]),
            helped_count=int(row["helped_count"]),
            updated_at=str(row["updated_at"]),
        )

    def save(
        self,
        *,
        enabled: bool,
        mode: str,
        energy: float,
        curiosity: float,
        boredom: float,
        affinity: float,
        desk_fatigue_min: float,
        total_episodes: int | None = None,
        helped_count: int | None = None,
    ) -> None:
        with self._db.connection() as conn:
            if total_episodes is not None and helped_count is not None:
                conn.execute(
                    """
                    UPDATE autonomy_state
                    SET enabled = ?, mode = ?, energy = ?, curiosity = ?,
                        boredom = ?, affinity = ?, desk_fatigue_min = ?,
                        total_episodes = ?, helped_count = ?, updated_at = datetime('now')
                    WHERE id = 1
                    """,
                    (
                        1 if enabled else 0,
                        mode,
                        energy,
                        curiosity,
                        boredom,
                        affinity,
                        desk_fatigue_min,
                        int(total_episodes),
                        int(helped_count),
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE autonomy_state
                    SET enabled = ?, mode = ?, energy = ?, curiosity = ?,
                        boredom = ?, affinity = ?, desk_fatigue_min = ?,
                        updated_at = datetime('now')
                    WHERE id = 1
                    """,
                    (
                        1 if enabled else 0,
                        mode,
                        energy,
                        curiosity,
                        boredom,
                        affinity,
                        desk_fatigue_min,
                    ),
                )

    def increment_counters(self, *, episodes_delta: int = 0, helped_delta: int = 0) -> None:
        with self._db.connection() as conn:
            conn.execute(
                """
                UPDATE autonomy_state
                SET total_episodes = total_episodes + ?,
                    helped_count = helped_count + ?,
                    updated_at = datetime('now')
                WHERE id = 1
                """,
                (int(episodes_delta), int(helped_delta)),
            )


class TelemetrySampleRepository:
    """Registro agrupado de telemetría con retención automática para microSD."""

    def __init__(self, db: Database) -> None:
        self._db = db

    def record_batch(
        self,
        samples: list[dict[str, Any]],
        *,
        max_rows: int = 20000,
    ) -> int:
        if not samples:
            return 0
        normalized = [
            {**sample, "sampled_at": sample.get("sampled_at")}
            for sample in samples
        ]
        with self._db.connection() as conn:
            conn.executemany(
                """
                INSERT INTO telemetry_samples (
                    sampled_at,
                    battery_volts, cliff_ir, head_angle_deg, lift_height_mm,
                    is_on_charger, is_picked_up, motion_score, presence_detected,
                    brightness, active_mode, control_level,
                    energy, curiosity, boredom, affinity, desk_fatigue_min
                )
                VALUES (
                    COALESCE(:sampled_at, datetime('now')),
                    :battery_volts, :cliff_ir, :head_angle_deg, :lift_height_mm,
                    :is_on_charger, :is_picked_up, :motion_score, :presence_detected,
                    :brightness, :active_mode, :control_level,
                    :energy, :curiosity, :boredom, :affinity, :desk_fatigue_min
                )
                """,
                normalized,
            )
            if max_rows > 0:
                row = conn.execute("SELECT COUNT(*) AS cnt FROM telemetry_samples").fetchone()
                total = int(row["cnt"]) if row is not None else 0
                if total > max_rows:
                    excess = total - max_rows
                    conn.execute(
                        """
                        DELETE FROM telemetry_samples
                        WHERE id IN (
                            SELECT id FROM telemetry_samples ORDER BY id ASC LIMIT ?
                        )
                        """,
                        (excess,),
                    )
        return len(samples)

    def recent(self, limit: int = 60) -> list[dict[str, Any]]:
        with self._db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM telemetry_samples ORDER BY id DESC LIMIT ?",
                (max(1, min(500, int(limit))),),
            ).fetchall()
        return [dict(row) for row in rows]

    def count(self) -> int:
        with self._db.connection() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM telemetry_samples").fetchone()
        return int(row["cnt"]) if row is not None else 0


class BehaviorEpisodeRepository:
    """Bitácora estructurada de episodios autónomos y feedback para mejora continua."""

    def __init__(self, db: Database) -> None:
        self._db = db

    @staticmethod
    def _to_record(row: Any) -> BehaviorEpisodeRecord:
        return BehaviorEpisodeRecord(
            id=int(row["id"]),
            episode_type=str(row["episode_type"]),
            behavior_code=str(row["behavior_code"]),
            layer=str(row["layer"]),
            mode=str(row["mode"]),
            trigger_reason=str(row["trigger_reason"]),
            summary_key=str(row["summary_key"]),
            summary_params=json.loads(row["summary_params_json"]),
            context=json.loads(row["context_json"]),
            outcome=str(row["outcome"]),
            user_feedback=str(row["user_feedback"]) if row["user_feedback"] is not None else None,
            reward_score=float(row["reward_score"]) if row["reward_score"] is not None else None,
            duration_ms=int(row["duration_ms"]),
            started_at=str(row["started_at"]),
            ended_at=str(row["ended_at"]) if row["ended_at"] is not None else None,
        )

    def start_episode(
        self,
        *,
        episode_type: str,
        behavior_code: str,
        layer: str,
        mode: str,
        trigger_reason: str,
        summary_key: str,
        summary_params: dict[str, Any] | None = None,
        context: dict[str, Any] | None = None,
    ) -> int:
        with self._db.connection() as conn:
            cur = conn.execute(
                """
                INSERT INTO behavior_episodes (
                    episode_type, behavior_code, layer, mode, trigger_reason,
                    summary_key, summary_params_json, context_json, outcome
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'in_progress')
                """,
                (
                    episode_type,
                    behavior_code,
                    layer,
                    mode,
                    trigger_reason,
                    summary_key,
                    serialize_json(summary_params or {}),
                    serialize_json(context or {}),
                ),
            )
            return int(cur.lastrowid)

    def finish_episode(
        self,
        episode_id: int,
        *,
        outcome: str,
        duration_ms: int,
        reward_score: float | None = None,
    ) -> None:
        with self._db.connection() as conn:
            conn.execute(
                """
                UPDATE behavior_episodes
                SET outcome = ?,
                    duration_ms = ?,
                    reward_score = COALESCE(reward_score, ?),
                    ended_at = datetime('now')
                WHERE id = ?
                """,
                (outcome, max(0, int(duration_ms)), reward_score, int(episode_id)),
            )

    def set_feedback(
        self,
        episode_id: int,
        *,
        feedback: str,
        reward_score: float,
    ) -> BehaviorEpisodeRecord | None:
        if feedback not in ("helped", "not_now", "focus_now"):
            raise ValueError(f"Feedback inválido: '{feedback}'")
        with self._db.connection() as conn:
            cur = conn.execute(
                """
                UPDATE behavior_episodes
                SET user_feedback = ?, reward_score = ?
                WHERE id = ?
                """,
                (feedback, float(reward_score), int(episode_id)),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM behavior_episodes WHERE id = ?",
                (int(episode_id),),
            ).fetchone()
        return self._to_record(row) if row is not None else None

    def get(self, episode_id: int) -> BehaviorEpisodeRecord | None:
        with self._db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM behavior_episodes WHERE id = ?",
                (int(episode_id),),
            ).fetchone()
        return self._to_record(row) if row is not None else None

    def recent(self, limit: int = 20) -> list[BehaviorEpisodeRecord]:
        with self._db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM behavior_episodes ORDER BY id DESC LIMIT ?",
                (max(1, min(200, int(limit))),),
            ).fetchall()
        return [self._to_record(row) for row in rows]
