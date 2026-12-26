"""Gestor de conexiones SQLite y ejecución idempotente de migraciones."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from bitxo.db.schema import (
    DEFAULT_LSCH_SIGNS,
    DEFAULT_OLED_EXPRESSIONS,
    DEFAULT_PERMISSIONS,
    DEFAULT_ROLES,
    DEFAULT_SETTINGS,
    SCHEMA_VERSION_1_SQL,
    SCHEMA_VERSION_2_SQL,
    SCHEMA_VERSION_3_SQL,
    serialize_json,
)


class Database:
    """Capa de acceso SQLite en modo WAL con migraciones y semillas idempotentes."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self._is_memory = str(self.db_path) == ":memory:"
        self._memory_conn: sqlite3.Connection | None = None
        if not self._is_memory:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

    def _connect(self) -> sqlite3.Connection:
        if self._is_memory:
            if self._memory_conn is None:
                conn = sqlite3.connect(":memory:", timeout=10.0, check_same_thread=False)
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys = ON;")
                self._memory_conn = conn
            return self._memory_conn

        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        return conn

    def close(self) -> None:
        """Cierra la conexión en memoria si aplica."""
        if self._memory_conn is not None:
            self._memory_conn.close()
            self._memory_conn = None

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        """Entrega una conexión transaccional con commit/rollback automático."""
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            if not self._is_memory:
                conn.close()

    def initialize(self) -> None:
        """Ejecuta migraciones pendientes y semillas iniciales de forma idempotente."""
        with self.connection() as conn:
            conn.executescript(SCHEMA_VERSION_1_SQL)
            conn.executescript(SCHEMA_VERSION_2_SQL)
            conn.executescript(SCHEMA_VERSION_3_SQL)
            applied = {
                int(row["version"])
                for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
            }
            if 1 not in applied:
                conn.execute(
                    "INSERT INTO schema_migrations (version, name) VALUES (?, ?)",
                    (1, "initial_bitxo_schema"),
                )
            if 2 not in applied:
                conn.execute(
                    "INSERT INTO schema_migrations (version, name) VALUES (?, ?)",
                    (2, "auth_acl_audio_lights_schema"),
                )
            if 3 not in applied:
                conn.execute(
                    "INSERT INTO schema_migrations (version, name) VALUES (?, ?)",
                    (3, "autonomy_telemetry_episodes_schema"),
                )
            self._seed_defaults(conn)

    def _seed_defaults(self, conn: sqlite3.Connection) -> None:
        for key, (value, description) in DEFAULT_SETTINGS.items():
            conn.execute(
                """
                INSERT OR IGNORE INTO settings (key, value_json, description)
                VALUES (?, ?, ?)
                """,
                (key, serialize_json(value), description),
            )

        conn.execute(
            """
            INSERT OR IGNORE INTO robot_state (id, mood, sarcasm_level, energy_level, boredom_level)
            VALUES (1, 'neutral', 0.75, 1.0, 0.0)
            """
        )

        conn.execute(
            """
            INSERT OR IGNORE INTO autonomy_state (
                id, enabled, mode, energy, curiosity, boredom, affinity, desk_fatigue_min
            )
            VALUES (1, 1, 'companion', 0.85, 0.55, 0.15, 0.60, 0.0)
            """
        )

        for name, desc_key, params in DEFAULT_OLED_EXPRESSIONS:
            conn.execute(
                """
                INSERT OR IGNORE INTO oled_expressions (name, description_key, params_json, enabled)
                VALUES (?, ?, ?, 1)
                """,
                (name, desc_key, serialize_json(params)),
            )

        for code, standard, display_name, action_type, payload in DEFAULT_LSCH_SIGNS:
            conn.execute(
                """
                INSERT OR IGNORE INTO sign_definitions
                    (code, standard, display_name, action_type, action_payload_json, enabled)
                VALUES (?, ?, ?, ?, ?, 1)
                """,
                (code, standard, display_name, action_type, serialize_json(payload)),
            )

        for perm_code, desc_key in DEFAULT_PERMISSIONS:
            conn.execute(
                """
                INSERT OR IGNORE INTO permissions (code, description_key)
                VALUES (?, ?)
                """,
                (perm_code, desc_key),
            )

        for role_code, name_key, desc_key, perm_codes in DEFAULT_ROLES:
            conn.execute(
                """
                INSERT OR IGNORE INTO roles (code, name_key, description_key, is_system)
                VALUES (?, ?, ?, 1)
                """,
                (role_code, name_key, desc_key),
            )
            role_row = conn.execute(
                "SELECT id FROM roles WHERE code = ?", (role_code,)
            ).fetchone()
            assert role_row is not None
            role_id = int(role_row["id"])
            for perm_code in perm_codes:
                perm_row = conn.execute(
                    "SELECT id FROM permissions WHERE code = ?", (perm_code,)
                ).fetchone()
                if perm_row is not None:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO role_permissions (role_id, permission_id)
                        VALUES (?, ?)
                        """,
                        (role_id, int(perm_row["id"])),
                    )
