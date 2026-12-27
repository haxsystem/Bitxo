"""CLI para iniciar el servidor web en tiempo real de Bitxo (FastAPI + WebSocket)."""

from __future__ import annotations

import argparse
import logging
import sys

from bitxo.auth import AuthService
from bitxo.autonomy import AutonomyEngine
from bitxo.config import load_runtime_config
from bitxo.db import (
    AutonomyStateRepository,
    BehaviorEpisodeRepository,
    Database,
    InteractionLogRepository,
    OledExpressionRepository,
    RobotStateRepository,
    SettingsRepository,
    SpatialMapRepository,
    SurfaceProfileRepository,
    TelemetrySampleRepository,
)
from bitxo.i18n import Translator
from bitxo.robot import (
    BitxoRobotClient,
    CliffSafetyGuardian,
    CozmoWifiMonitor,
    OledExpressionEngine,
    PyCozmoTransport,
    SpatialGuardMap,
)
from bitxo.web.app import create_app
from bitxo.web.hub import BitxoWebHub


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bitxo-web",
        description="Inicia el panel web en tiempo real de Bitxo (cámara, mapa 2D, telemetría y control seguro).",
    )
    parser.add_argument("--host", default=None, help="Host de escucha (por defecto BITXO_WEB_HOST / 0.0.0.0).")
    parser.add_argument("--port", type=int, default=None, help="Puerto HTTP/WS (por defecto BITXO_WEB_PORT / 8080).")
    parser.add_argument("--locale", default=None, help="Idioma inicial (es-419 o en-US).")
    parser.add_argument(
        "--no-auto-connect",
        action="store_true",
        help="Arranca el panel sin conectar automáticamente a Cozmo (puedes conectar desde la UI).",
    )
    parser.add_argument(
        "--no-camera",
        action="store_true",
        help="Conecta a Cozmo sin iniciar stream de cámara automáticamente (útil para diagnosticar Wi-Fi).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    runtime = load_runtime_config()
    logging.basicConfig(
        level=getattr(logging, runtime.log_level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    db = Database(runtime.db_path)
    db.initialize()

    settings = SettingsRepository(db)
    locale = args.locale or runtime.locale or settings.get_str("locale")
    translator = Translator(locale=locale)

    try:
        import uvicorn
    except ImportError:
        print(translator.t("web.server.dependencies_missing"), file=sys.stderr)
        return 1

    oled_repo = OledExpressionRepository(db)
    surface_repo = SurfaceProfileRepository(db)
    spatial_repo = SpatialMapRepository(db)
    state_repo = RobotStateRepository(db)
    logs_repo = InteractionLogRepository(db)
    autonomy_state_repo = AutonomyStateRepository(db)
    telemetry_repo = TelemetrySampleRepository(db)
    episodes_repo = BehaviorEpisodeRepository(db)

    oled = OledExpressionEngine(oled_repo)
    spatial_map = SpatialGuardMap(
        cell_size_mm=settings.get_float("safety.cell_size_mm"),
        cliff_margin_mm=settings.get_float("safety.cliff_margin_mm"),
        sensor_front_offset_mm=settings.get_float("safety.sensor_front_offset_mm"),
        repository=spatial_repo,
    )
    guardian = CliffSafetyGuardian(
        settings=settings,
        surface_profiles=surface_repo,
        spatial_map=spatial_map,
    )
    active_channels = tuple(int(c) for c in settings.get("safety.cliff_active_channels"))
    robot = BitxoRobotClient(
        transport=PyCozmoTransport(active_cliff_channels=active_channels),
        guardian=guardian,
        oled=oled,
        settings=settings,
        logs=logs_repo,
        translator=translator,
    )
    auth_service = AuthService(db, settings, env_access_token=runtime.access_token)
    wifi_monitor = CozmoWifiMonitor()
    autonomy_engine = AutonomyEngine(
        robot=robot,
        settings=settings,
        autonomy_state_repo=autonomy_state_repo,
        telemetry_repo=telemetry_repo,
        episodes_repo=episodes_repo,
        robot_state_repo=state_repo,
        logs=logs_repo,
        translator=translator,
        wifi_monitor=wifi_monitor,
    )
    hub = BitxoWebHub(
        robot=robot,
        settings=settings,
        oled_repo=oled_repo,
        robot_state_repo=state_repo,
        logs=logs_repo,
        translator=translator,
        auth=auth_service,
        autonomy=autonomy_engine,
        wifi_monitor=wifi_monitor,
    )

    try:
        app = create_app(
            hub=hub,
            auth=auth_service,
            runtime=runtime,
            translator=translator,
            auto_connect_robot=not args.no_auto_connect,
            enable_camera_on_connect=not args.no_camera,
        )
    except ImportError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    host = args.host or runtime.web_host
    port = args.port or runtime.web_port
    print(translator.t("web.server.started", host=host, port=port))
    uvicorn.run(app, host=host, port=port, log_level=runtime.log_level.lower())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
