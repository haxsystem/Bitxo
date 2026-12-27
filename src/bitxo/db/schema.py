"""Esquema SQLite versionado y semillas iniciales idempotentes para Bitxo."""

from __future__ import annotations

import json
from typing import Any

SCHEMA_VERSION_1_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    description TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS surface_profiles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    baseline_ir REAL NOT NULL,
    std_dev_ir REAL NOT NULL,
    cliff_threshold REAL NOT NULL,
    min_contrast_ok INTEGER NOT NULL CHECK (min_contrast_ok IN (0, 1)),
    sample_count INTEGER NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 0 CHECK (is_active IN (0, 1)),
    calibrated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS spatial_cells (
    profile_id INTEGER NOT NULL,
    grid_x INTEGER NOT NULL,
    grid_y INTEGER NOT NULL,
    cell_size_mm REAL NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('safe', 'cliff', 'obstacle')),
    confidence REAL NOT NULL DEFAULT 1.0,
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (profile_id, grid_x, grid_y),
    FOREIGN KEY (profile_id) REFERENCES surface_profiles(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS robot_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    mood TEXT NOT NULL,
    sarcasm_level REAL NOT NULL,
    energy_level REAL NOT NULL,
    boredom_level REAL NOT NULL,
    last_person_id INTEGER,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS persons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    real_name TEXT NOT NULL,
    nickname TEXT,
    affinity_score REAL NOT NULL DEFAULT 0.5,
    seen_count INTEGER NOT NULL DEFAULT 0,
    last_seen_at TEXT,
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS face_embeddings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    person_id INTEGER NOT NULL,
    model_name TEXT NOT NULL,
    embedding_json TEXT NOT NULL,
    captured_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (person_id) REFERENCES persons(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sign_definitions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    standard TEXT NOT NULL,
    display_name TEXT NOT NULL,
    action_type TEXT NOT NULL,
    action_payload_json TEXT NOT NULL DEFAULT '{}',
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS sign_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sign_id INTEGER NOT NULL,
    landmarks_json TEXT NOT NULL,
    handedness TEXT NOT NULL DEFAULT 'unknown',
    captured_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (sign_id) REFERENCES sign_definitions(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS oled_expressions (
    name TEXT PRIMARY KEY,
    description_key TEXT NOT NULL,
    params_json TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS interaction_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    source TEXT NOT NULL,
    person_id INTEGER,
    summary TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (person_id) REFERENCES persons(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_spatial_cells_state
    ON spatial_cells (profile_id, state);
CREATE INDEX IF NOT EXISTS idx_interaction_logs_created
    ON interaction_logs (created_at DESC);
"""

SCHEMA_VERSION_2_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    must_change_password INTEGER NOT NULL DEFAULT 0 CHECK (must_change_password IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_login_at TEXT
);

CREATE TABLE IF NOT EXISTS roles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    name_key TEXT NOT NULL,
    description_key TEXT NOT NULL,
    is_system INTEGER NOT NULL DEFAULT 1 CHECK (is_system IN (0, 1)),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS permissions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE,
    description_key TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS role_permissions (
    role_id INTEGER NOT NULL,
    permission_id INTEGER NOT NULL,
    PRIMARY KEY (role_id, permission_id),
    FOREIGN KEY (role_id) REFERENCES roles(id) ON DELETE CASCADE,
    FOREIGN KEY (permission_id) REFERENCES permissions(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS user_roles (
    user_id INTEGER NOT NULL,
    role_id INTEGER NOT NULL,
    PRIMARY KEY (user_id, role_id),
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
    FOREIGN KEY (role_id) REFERENCES roles(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS auth_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    ip_address TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    last_seen_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS auth_audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    user_id INTEGER,
    ip_address TEXT NOT NULL DEFAULT '',
    success INTEGER NOT NULL CHECK (success IN (0, 1)),
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_auth_sessions_user_active
    ON auth_sessions (user_id, revoked_at, expires_at);
CREATE INDEX IF NOT EXISTS idx_auth_audit_created
    ON auth_audit_logs (created_at DESC);
"""

SCHEMA_VERSION_3_SQL = """
CREATE TABLE IF NOT EXISTS autonomy_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    mode TEXT NOT NULL DEFAULT 'companion'
        CHECK (mode IN ('companion', 'focus', 'play', 'manual_only')),
    energy REAL NOT NULL DEFAULT 0.85,
    curiosity REAL NOT NULL DEFAULT 0.55,
    boredom REAL NOT NULL DEFAULT 0.15,
    affinity REAL NOT NULL DEFAULT 0.60,
    desk_fatigue_min REAL NOT NULL DEFAULT 0.0,
    total_episodes INTEGER NOT NULL DEFAULT 0,
    helped_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS telemetry_samples (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sampled_at TEXT NOT NULL DEFAULT (datetime('now')),
    battery_volts REAL NOT NULL,
    cliff_ir REAL NOT NULL,
    head_angle_deg REAL NOT NULL,
    lift_height_mm REAL NOT NULL,
    is_on_charger INTEGER NOT NULL CHECK (is_on_charger IN (0, 1)),
    is_picked_up INTEGER NOT NULL CHECK (is_picked_up IN (0, 1)),
    motion_score REAL NOT NULL DEFAULT 0.0,
    presence_detected INTEGER NOT NULL DEFAULT 0 CHECK (presence_detected IN (0, 1)),
    brightness REAL NOT NULL DEFAULT 0.0,
    active_mode TEXT NOT NULL DEFAULT 'companion',
    control_level TEXT NOT NULL DEFAULT 'L3',
    energy REAL NOT NULL DEFAULT 0.85,
    curiosity REAL NOT NULL DEFAULT 0.55,
    boredom REAL NOT NULL DEFAULT 0.15,
    affinity REAL NOT NULL DEFAULT 0.60,
    desk_fatigue_min REAL NOT NULL DEFAULT 0.0
);

CREATE TABLE IF NOT EXISTS behavior_episodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    episode_type TEXT NOT NULL,
    behavior_code TEXT NOT NULL,
    layer TEXT NOT NULL CHECK (layer IN ('deterministic', 'non_deterministic')),
    mode TEXT NOT NULL,
    trigger_reason TEXT NOT NULL,
    summary_key TEXT NOT NULL,
    summary_params_json TEXT NOT NULL DEFAULT '{}',
    context_json TEXT NOT NULL DEFAULT '{}',
    outcome TEXT NOT NULL DEFAULT 'completed'
        CHECK (outcome IN ('in_progress', 'completed', 'interrupted_manual', 'interrupted_safety', 'skipped_blocked')),
    user_feedback TEXT
        CHECK (user_feedback IS NULL OR user_feedback IN ('helped', 'not_now', 'focus_now')),
    reward_score REAL,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL DEFAULT (datetime('now')),
    ended_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_telemetry_samples_sampled_at
    ON telemetry_samples (sampled_at DESC);
CREATE INDEX IF NOT EXISTS idx_behavior_episodes_started_at
    ON behavior_episodes (started_at DESC);
CREATE INDEX IF NOT EXISTS idx_behavior_episodes_code
    ON behavior_episodes (behavior_code, started_at DESC);
"""

# Catálogo dinámico de permisos ACL administrables desde SQLite.
DEFAULT_PERMISSIONS: list[tuple[str, str]] = [
    ("panel:view", "acl.perm.panel_view"),
    ("robot:control", "acl.perm.robot_control"),
    ("robot:calibrate", "acl.perm.robot_calibrate"),
    ("audio:manage", "acl.perm.audio_manage"),
    ("lights:manage", "acl.perm.lights_manage"),
    ("autonomy:manage", "acl.perm.autonomy_manage"),
    ("toys:manage", "acl.perm.toys_manage"),
    ("games:manage", "acl.perm.games_manage"),
    ("settings:manage", "acl.perm.settings_manage"),
    ("users:manage", "acl.perm.users_manage"),
    ("audit:view", "acl.perm.audit_view"),
]

# Roles base que agrupan capacidades (la autorización evalúa permisos, no nombres de rol).
DEFAULT_ROLES: list[tuple[str, str, str, list[str]]] = [
    (
        "admin",
        "acl.role.admin.name",
        "acl.role.admin.desc",
        [perm for perm, _ in DEFAULT_PERMISSIONS],
    ),
    (
        "operator",
        "acl.role.operator.name",
        "acl.role.operator.desc",
        [
            "panel:view",
            "robot:control",
            "robot:calibrate",
            "audio:manage",
            "lights:manage",
            "autonomy:manage",
            "toys:manage",
            "games:manage",
        ],
    ),
    (
        "viewer",
        "acl.role.viewer.name",
        "acl.role.viewer.desc",
        ["panel:view"],
    ),
]

# Parámetros iniciales versionados que se siembran en BD para administración dinámica.
DEFAULT_SETTINGS: dict[str, tuple[Any, str]] = {
    "locale": ("es-419", "Idioma principal del sistema (es-419 / en-US)."),
    "ai.provider": ("gemini", "Proveedor de IA activo para personalidad e interpretación multimodal."),
    "ai.model": ("gemini-2.5-flash", "Modelo multimodal del proveedor activo."),
    "personality.style": ("ironic_playful", "Perfil de personalidad activo de Bitxo."),
    "personality.default_sarcasm": (0.75, "Nivel base de sarcasmo (0.0 a 1.0)."),
    "sign_language.standard": ("LSCh", "Estándar principal de lengua de señas (Lengua de Señas Chilena)."),
    "audio.mode": ("all", "Modo de salida de audio: silent, sfx, tts o all (sfx + tts)."),
    "audio.volume": (65, "Volumen del parlante de Cozmo (0 a 100%)."),
    "audio.output_device": ("cozmo_speaker", "Dispositivo de salida de audio: cozmo_speaker o pi_speaker."),
    "audio.tts_engine": ("piper", "Motor local de síntesis de voz en español."),
    "audio.tts_voice": ("es_MX-claude-high", "Voz TTS por defecto para Piper."),
    "lights.backpack_preset": ("idle_blue", "Patrón/color activo para los 5 LEDs RGB del lomo de Cozmo."),
    "security.session_ttl_hours": (24, "Duración en horas de una sesión autenticada en el panel web."),
    "security.login_max_attempts": (5, "Máximo de intentos fallidos de inicio de sesión por ventana."),
    "security.login_window_seconds": (300, "Ventana de bloqueo anti fuerza bruta en segundos."),
    "security.allowed_origins": ([], "Lista adicional de orígenes HTTPS/HTTP permitidos para WebSocket."),
    "safety.max_drive_speed_mmps": (45.0, "Velocidad máxima segura de desplazamiento en mm/s."),
    "safety.retreat_speed_mmps": (42.0, "Velocidad de retroceso recto de emergencia en mm/s."),
    "safety.retreat_duration_s": (0.85, "Duración del retroceso recto al detectar abismo (s)."),
    "safety.cliff_drop_ratio": (0.18, "Proporción sobre la media IR bajo la cual se dispara abismo."),
    "safety.cliff_active_channels": ([0], "Índices de canales IR físicos activos en cliff_data_raw (Cozmo 1.0 usa [0])."),
    "safety.cliff_min_baseline_ir": (120.0, "Lectura IR mínima aceptable para considerar calibrable una mesa."),
    "safety.cliff_min_drop_delta": (35.0, "Caída mínima absoluta en IR requerida para distinguir abismo."),
    "safety.cliff_margin_mm": (45.0, "Margen interno de geocerca alrededor de bordes registrados (mm)."),
    "safety.sensor_front_offset_mm": (32.0, "Distancia desde el centro de Cozmo hasta su sensor IR frontal (mm)."),
    "safety.cell_size_mm": (25.0, "Resolución de cada celda del mapa espacial 2D (mm)."),
    "safety.picked_up_accel_z_min": (6500.0, "Umbral mínimo de aceleración Z para asumir apoyo en superficie."),
    "battery.low_volts": (3.70, "Voltaje de advertencia de batería baja."),
    "battery.critical_volts": (3.55, "Voltaje crítico para modo agonía dramática y bloqueo de avance."),
    "battery.charging_volts": (4.15, "Voltaje indicativo de carga en base."),
    "oled.fps": (12, "Tasa objetivo de actualización de animaciones OLED (estable para ESP8266)."),
    "oled.interactive_transition_steps": (1, "Pasos de transición OLED al seleccionar gestos en el panel (1 = instantáneo)."),
    "camera.stream_max_fps": (5, "Tasa máxima de envío de frames de cámara por WebSocket (óptimo Pi 3B)."),
    "camera.jpeg_quality": (65, "Calidad JPEG (1-95) para transmisión de cámara en vivo."),
    "camera.auto_ir_light": (True, "Activa automáticamente el LED IR frontal en poca luz."),
    "camera.auto_ir_light_threshold": (52.0, "Brillo medio (0-255) bajo el cual se enciende el LED IR."),
    "web.telemetry_hz": (6.0, "Frecuencia máxima de difusión de telemetría por WebSocket (Hz)."),
    "web.step_drive_duration_s": (0.75, "Duración de cada paso simple de avance/retroceso (s)."),
    "web.turn_speed_mmps": (42.0, "Velocidad diferencial de giro controlado desde panel (mm/s)."),
    "web.turn_duration_s": (0.55, "Duración de cada paso simple de giro controlado (s)."),
    "web.hold_drive_lease_s": (1.5, "Tiempo máximo sin renovación antes de frenado automático en control continuo (s)."),
    "autonomy.enabled": (True, "Activa o pausa el motor autónomo del compañero en segundo plano."),
    "autonomy.mode": ("companion", "Modo operativo de autonomía: companion, focus, play o manual_only."),
    "autonomy.manual_override_cooldown_s": (20.0, "Segundos de reserva manual (L1) tras cualquier acción del usuario."),
    "autonomy.tick_interval_s": (1.0, "Frecuencia base de evaluación del motor autónomo (segundos)."),
    "autonomy.micro_life_min_interval_s": (12.0, "Intervalo mínimo en segundos entre micro-gestos orgánicos."),
    "autonomy.initiative_cooldown_s": (75.0, "Cooldown mínimo en segundos entre iniciativas proactivas."),
    "autonomy.desk_fatigue_nudge_min": (45.0, "Minutos continuos en escritorio antes de sugerir micro-pausa anti-ansiedad."),
    "autonomy.motion_threshold": (4.5, "Umbral de movimiento neto sobre ruido ISO (0-255) para presencia humana."),
    "autonomy.presence_hold_s": (90.0, "Segundos que se sostiene presencia tras detectar actividad reciente."),
    "autonomy.absence_greet_s": (180.0, "Segundos de ausencia requeridos para saludar al regresar al escritorio."),
    "autonomy.telemetry_sample_interval_s": (10.0, "Intervalo en segundos para persistir muestras en telemetry_samples."),
    "autonomy.telemetry_max_rows": (20000, "Tope máximo de filas en telemetry_samples (protección microSD)."),
    "autonomy.allow_safe_movement": (False, "Permite micro-giros seguros en autonomía cuando la mesa está calibrada y fuera de base."),
    "autonomy.auto_connect_enabled": (True, "Conecta automáticamente con Cozmo al detectar enlace Wi-Fi sin abrir el panel web."),
    "autonomy.auto_connect_retry_s": (4.0, "Intervalo base en segundos entre intentos automáticos de conexión."),
    "autonomy.await_signal_timeout_s": (12.0, "Segundos esperando una señal física al sacar a Cozmo de su base antes de pasar a Compañía."),
    "autonomy.auto_transitions_enabled": (True, "Habilita transiciones autónomas entre modos (fatiga PC -> Juego, fin Foco -> Juego, etc.)."),
    "autonomy.focus_block_min": (45.0, "Duración de un bloque de Modo Foco (minutos) antes de invitar a pausa activa."),
    "autonomy.play_max_min": (4.0, "Duración máxima en Modo Juego (minutos) antes de volver suavemente a Compañía."),
    "autonomy.explore_enabled": (True, "Permite que en Modo Compañía recorra y descubra su escritorio de forma segura."),
    "autonomy.explore_max_radius_mm": (250.0, "Radio máximo de exploración desde el origen sobre el escritorio (mm)."),
    "autonomy.explore_step_speed_mmps": (36.0, "Velocidad controlada de desplazamiento al explorar el escritorio (mm/s)."),
    "autonomy.explore_step_duration_s": (0.55, "Duración de cada paso prudente de exploración (segundos)."),
    "autonomy.surface_auto_verify_tolerance": (0.28, "Tolerancia relativa respecto al IR calibrado para validar la mesa al salir de la base."),
    "signals.enabled": (True, "Habilita señales físicas sin panel web (botón del lomo, gestos en cámara y tacto en brazo)."),
    "signals.button_1tap_action": ("ack_or_companion", "Acción al pulsar 1 vez el botón del lomo de Cozmo."),
    "signals.button_2tap_action": ("mode_play", "Acción al pulsar 2 veces el botón del lomo de Cozmo."),
    "signals.button_3tap_action": ("mode_focus", "Acción al pulsar 3 veces el botón del lomo de Cozmo."),
    "signals.button_long_action": ("toggle_autonomy", "Acción al mantener pulsado el botón del lomo de Cozmo (>= 1,2 s)."),
    "signals.camera_cover_action": ("mode_focus", "Acción al cubrir brevemente la cámara con la palma (~1 s)."),
    "signals.camera_wave_action": ("mode_play", "Acción al saludar con la mano lateralmente frente a la cámara."),
    "signals.lift_touch_action": ("high_five_ack", "Acción al tocar el brazo levantado durante una invitación Choca esos cinco."),
}

# Catálogo inicial de expresiones OLED (128x64 lógico -> submuestreado a 128x32 real).
DEFAULT_OLED_EXPRESSIONS: list[tuple[str, str, dict[str, Any]]] = [
    (
        "neutral",
        "oled.expression.neutral.desc",
        {
            "left_eye": {"cx": 38, "cy": 32, "w": 30, "h": 34, "r": 9, "upper_lid": 0.0, "lower_lid": 0.0, "lid_angle": 0.0},
            "right_eye": {"cx": 90, "cy": 32, "w": 30, "h": 34, "r": 9, "upper_lid": 0.0, "lower_lid": 0.0, "lid_angle": 0.0},
            "overlay": None,
        },
    ),
    (
        "sarcastic",
        "oled.expression.sarcastic.desc",
        {
            "left_eye": {"cx": 38, "cy": 30, "w": 30, "h": 36, "r": 9, "upper_lid": 0.12, "lower_lid": 0.0, "lid_angle": -10.0},
            "right_eye": {"cx": 90, "cy": 34, "w": 32, "h": 28, "r": 7, "upper_lid": 0.42, "lower_lid": 0.12, "lid_angle": 12.0},
            "overlay": None,
        },
    ),
    (
        "side_eye",
        "oled.expression.side_eye.desc",
        {
            "left_eye": {"cx": 50, "cy": 34, "w": 26, "h": 30, "r": 7, "upper_lid": 0.38, "lower_lid": 0.08, "lid_angle": 0.0},
            "right_eye": {"cx": 102, "cy": 34, "w": 26, "h": 30, "r": 7, "upper_lid": 0.38, "lower_lid": 0.08, "lid_angle": 0.0},
            "overlay": None,
        },
    ),
    (
        "suspicious",
        "oled.expression.suspicious.desc",
        {
            "left_eye": {"cx": 38, "cy": 34, "w": 34, "h": 24, "r": 5, "upper_lid": 0.48, "lower_lid": 0.25, "lid_angle": 6.0},
            "right_eye": {"cx": 90, "cy": 34, "w": 34, "h": 24, "r": 5, "upper_lid": 0.48, "lower_lid": 0.25, "lid_angle": -6.0},
            "overlay": None,
        },
    ),
    (
        "unimpressed",
        "oled.expression.unimpressed.desc",
        {
            "left_eye": {"cx": 38, "cy": 34, "w": 32, "h": 28, "r": 6, "upper_lid": 0.52, "lower_lid": 0.0, "lid_angle": 0.0},
            "right_eye": {"cx": 90, "cy": 34, "w": 32, "h": 28, "r": 6, "upper_lid": 0.52, "lower_lid": 0.0, "lid_angle": 0.0},
            "overlay": None,
        },
    ),
    (
        "amused",
        "oled.expression.amused.desc",
        {
            "left_eye": {"cx": 38, "cy": 30, "w": 32, "h": 32, "r": 10, "upper_lid": 0.0, "lower_lid": 0.36, "lid_angle": -8.0},
            "right_eye": {"cx": 90, "cy": 30, "w": 32, "h": 32, "r": 10, "upper_lid": 0.0, "lower_lid": 0.36, "lid_angle": 8.0},
            "overlay": None,
        },
    ),
    (
        "cliff_panic",
        "oled.expression.cliff_panic.desc",
        {
            "left_eye": {"cx": 34, "cy": 30, "w": 22, "h": 44, "r": 9, "upper_lid": 0.0, "lower_lid": 0.0, "lid_angle": 0.0},
            "right_eye": {"cx": 94, "cy": 30, "w": 22, "h": 44, "r": 9, "upper_lid": 0.0, "lower_lid": 0.0, "lid_angle": 0.0},
            "overlay": "alert",
        },
    ),
    (
        "dramatic_battery",
        "oled.expression.dramatic_battery.desc",
        {
            "left_eye": {"cx": 34, "cy": 36, "w": 28, "h": 18, "r": 4, "upper_lid": 0.55, "lower_lid": 0.2, "lid_angle": -14.0},
            "right_eye": {"cx": 94, "cy": 36, "w": 28, "h": 18, "r": 4, "upper_lid": 0.55, "lower_lid": 0.2, "lid_angle": 14.0},
            "overlay": "low_battery",
        },
    ),
    (
        "thinking",
        "oled.expression.thinking.desc",
        {
            "left_eye": {"cx": 44, "cy": 24, "w": 28, "h": 28, "r": 9, "upper_lid": 0.15, "lower_lid": 0.0, "lid_angle": -5.0},
            "right_eye": {"cx": 96, "cy": 24, "w": 28, "h": 28, "r": 9, "upper_lid": 0.15, "lower_lid": 0.0, "lid_angle": -5.0},
            "overlay": "dots",
        },
    ),
    (
        "listening_sign",
        "oled.expression.listening_sign.desc",
        {
            "left_eye": {"cx": 40, "cy": 32, "w": 28, "h": 36, "r": 10, "upper_lid": 0.0, "lower_lid": 0.05, "lid_angle": 0.0},
            "right_eye": {"cx": 88, "cy": 32, "w": 28, "h": 36, "r": 10, "upper_lid": 0.0, "lower_lid": 0.05, "lid_angle": 0.0},
            "overlay": "sign_frame",
        },
    ),
    (
        "sleepy",
        "oled.expression.sleepy.desc",
        {
            "left_eye": {"cx": 38, "cy": 38, "w": 32, "h": 16, "r": 4, "upper_lid": 0.68, "lower_lid": 0.0, "lid_angle": -6.0},
            "right_eye": {"cx": 90, "cy": 38, "w": 32, "h": 16, "r": 4, "upper_lid": 0.68, "lower_lid": 0.0, "lid_angle": 6.0},
            "overlay": "zzz",
        },
    ),
]

# Vocabulario semilla de señas LSCh administrable desde SQLite (ampliable en Fase 4).
DEFAULT_LSCH_SIGNS: list[tuple[str, str, str, str, dict[str, Any]]] = [
    ("lsch_hola", "LSCh", "Hola", "greet", {"expression": "amused"}),
    ("lsch_alto", "LSCh", "Alto / Detente", "stop", {"expression": "suspicious"}),
    ("lsch_si", "LSCh", "Sí", "ack_yes", {"expression": "amused"}),
    ("lsch_no", "LSCh", "No", "ack_no", {"expression": "side_eye"}),
    ("lsch_gracias", "LSCh", "Gracias", "thank_reply", {"expression": "sarcastic"}),
    ("lsch_ven", "LSCh", "Ven aquí", "approach_safe", {"expression": "neutral"}),
    ("lsch_chiste", "LSCh", "Cuenta algo irónico", "ai_ironic_comment", {"expression": "sarcastic"}),
    ("lsch_dormir", "LSCh", "Descansa", "sleep_mode", {"expression": "sleepy"}),
]


def serialize_json(value: Any) -> str:
    """Serializa valores a JSON UTF-8 compacto y determinista."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
