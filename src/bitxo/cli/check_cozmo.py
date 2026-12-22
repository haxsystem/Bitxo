"""CLI de diagnóstico inicial de Fase 1 para Bitxo (Cozmo 1.0 + Raspberry Pi 3B)."""

from __future__ import annotations

import argparse
import logging
import sys
import time

from bitxo.config import load_runtime_config
from bitxo.db import (
    Database,
    InteractionLogRepository,
    OledExpressionRepository,
    SettingsRepository,
    SpatialMapRepository,
    SurfaceProfileRepository,
)
from bitxo.i18n import Translator, format_number
from bitxo.robot import (
    BitxoRobotClient,
    CliffSafetyGuardian,
    OledExpressionEngine,
    PyCozmoTransport,
    ReflexActionType,
    ReflexDirective,
    RobotConnectionError,
    SpatialGuardMap,
    render_ascii,
)

DEMO_EXPRESSIONS: tuple[str, ...] = (
    "neutral",
    "sarcastic",
    "side_eye",
    "suspicious",
    "unimpressed",
    "amused",
    "listening_sign",
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bitxo-check",
        description="Diagnóstico inicial de conexión, batería, calibración IR anticaídas y OLED para Bitxo.",
    )
    parser.add_argument(
        "--profile",
        default="escritorio_principal",
        help="Nombre del perfil de mesa/superficie para guardar la calibración IR.",
    )
    parser.add_argument(
        "--locale",
        default=None,
        help="Idioma de salida (es-419 o en-US). Por defecto usa BITXO_LOCALE.",
    )
    parser.add_argument(
        "--samples",
        type=int,
        default=35,
        help="Cantidad de muestras IR para calibrar la superficie (mínimo 10).",
    )
    parser.add_argument(
        "--skip-oled",
        action="store_true",
        help="Omite la secuencia de prueba de expresiones OLED.",
    )
    parser.add_argument(
        "--test-cliff-stop",
        action="store_true",
        help="Ejecuta prueba controlada de avance lento hacia un borde para validar freno reflejo.",
    )
    parser.add_argument(
        "--preview-oled-ascii",
        action="store_true",
        help="Muestra vistas previas ASCII de las expresiones OLED en terminal sin conectar a Cozmo.",
    )
    return parser


def _run_ascii_preview(oled: OledExpressionEngine, translator: Translator) -> int:
    print(f"=== {translator.t('cli.check.title')} ===")
    for name in DEMO_EXPRESSIONS:
        spec = oled.get_spec(name)
        frame = oled.render_expression(name)
        print()
        print(
            translator.t(
                "cli.check.oled_step",
                name=name,
                description=translator.t(spec.description_key),
            )
        )
        print(render_ascii(frame, scale_x=2, scale_y=2))
    print()
    print(translator.t("cli.check.done"))
    return 0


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
    oled_repo = OledExpressionRepository(db)
    oled = OledExpressionEngine(oled_repo)

    if args.preview_oled_ascii:
        return _run_ascii_preview(oled, translator)

    surface_repo = SurfaceProfileRepository(db)
    spatial_repo = SpatialMapRepository(db)
    logs_repo = InteractionLogRepository(db)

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
    client = BitxoRobotClient(
        transport=PyCozmoTransport(active_cliff_channels=active_channels),
        guardian=guardian,
        oled=oled,
        settings=settings,
        logs=logs_repo,
        translator=translator,
    )

    print(f"=== {translator.t('cli.check.title')} ===")
    print(translator.t("robot.connect.starting"))

    cliff_triggered = False

    def _on_reflex(directive: ReflexDirective) -> None:
        nonlocal cliff_triggered
        if directive.action == ReflexActionType.STOP_AND_RETREAT:
            cliff_triggered = True

    client.set_reflex_callback(_on_reflex)

    try:
        client.connect()
        print(translator.t("robot.connect.success"))

        telemetry = client.wait_for_telemetry(timeout_s=5.0)
        battery = client.assess_current_battery()
        battery_text = translator.t(
            battery.i18n_key,
            voltage=format_number(battery.voltage, locale, decimals=2),
            percent=battery.percent,
        )
        print(
            translator.t(
                "cli.check.telemetry",
                battery=battery_text,
                cliff_raw=format_number(telemetry.cliff_raw, locale, decimals=1),
                x_mm=format_number(telemetry.pose.x_mm, locale, decimals=1),
                y_mm=format_number(telemetry.pose.y_mm, locale, decimals=1),
                head_deg=format_number(telemetry.head_angle_deg, locale, decimals=1),
            )
        )

        # 1. Calibración de superficie IR (Capa 1).
        if telemetry.is_on_charger:
            print(translator.t("safety.calibration.on_charger"))
        print(
            translator.t(
                "safety.calibration.starting",
                profile=args.profile,
                samples=args.samples,
            )
        )
        calibration = client.calibrate_current_surface(
            args.profile,
            sample_count=args.samples,
            timeout_s=6.0,
        )
        print(translator.t(calibration.reason_key, **calibration.reason_params))

        # 2. Demostración de expresiones OLED irónicas (orugas detenidas).
        if not args.skip_oled:
            print(translator.t("cli.check.oled_demo"))
            for name in DEMO_EXPRESSIONS:
                spec = oled.get_spec(name)
                print(
                    translator.t(
                        "cli.check.oled_step",
                        name=name,
                        description=translator.t(spec.description_key),
                    )
                )
                client.show_expression(name, transition_steps=6)
                time.sleep(0.9)
            client.blink()

        # 3. Prueba opt-in controlada de freno reflejo ante borde.
        if args.test_cliff_stop:
            if not calibration.usable:
                print(translator.t("safety.not_calibrated"))
                return 2
            print(translator.t("cli.check.edge_test_prompt"))
            time.sleep(2.0)
            step_speed = min(30.0, settings.get_float("safety.max_drive_speed_mmps"))
            max_distance_mm = 300.0
            traveled_mm = 0.0
            step_duration_s = 0.35

            while traveled_mm < max_distance_mm and not cliff_triggered:
                outcome = client.safe_drive(step_speed, step_speed, duration_s=step_duration_s)
                if not outcome.executed:
                    if outcome.message:
                        print(outcome.message)
                    break
                time.sleep(step_duration_s + 0.05)
                traveled_mm += step_speed * step_duration_s

            if cliff_triggered:
                print(translator.t("cli.check.edge_test_triggered"))
            else:
                print(
                    translator.t(
                        "cli.check.edge_test_no_edge",
                        distance_mm=format_number(max_distance_mm, locale, decimals=0),
                    )
                )
        else:
            print(translator.t("cli.check.edge_test_skipped"))

        print(translator.t("cli.check.done"))
        return 0
    except RobotConnectionError as exc:
        print(translator.t("robot.connect.failed", reason=str(exc)), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    finally:
        client.disconnect()
        print(translator.t("robot.disconnected"))


if __name__ == "__main__":
    raise SystemExit(main())
