"""Pruebas de autenticación scrypt, sesiones revocables, ACL por comando y Origin WS."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from typing import Any

import numpy as np

from bitxo.auth import (
    AuthError,
    AuthService,
    PermissionDeniedError,
    RateLimitError,
    hash_password,
    verify_password,
)
from bitxo.db import (
    Database,
    InteractionLogRepository,
    OledExpressionRepository,
    RobotStateRepository,
    SettingsRepository,
    SpatialMapRepository,
    SurfaceProfileRepository,
)
from bitxo.i18n import Translator
from bitxo.robot import (
    BackpackLightSpec,
    BitxoRobotClient,
    CliffSafetyGuardian,
    OledExpressionEngine,
    SpatialGuardMap,
)
from bitxo.web import BitxoWebHub, is_origin_allowed


class _StubTransport:
    def __init__(self) -> None:
        self.connected = False
        self.volumes: list[int] = []
        self.audio_batches: list[list[bytes]] = []
        self.lights: list[BackpackLightSpec] = []

    def connect(self, on_telemetry: Any, on_camera_frame: Any = None) -> None:
        self.connected = True

    def disconnect(self) -> None:
        self.connected = False

    def drive_wheels(self, lwheel_speed: float, rwheel_speed: float, duration: float | None = None) -> None:
        pass

    def stop_all_motors(self) -> None:
        pass

    def set_head_angle(self, angle_rad: float) -> None:
        pass

    def set_lift_height(self, height_mm: float) -> None:
        pass

    def set_head_light(self, enable: bool) -> None:
        pass

    def enable_camera(self, enable: bool, color: bool = False) -> None:
        pass

    def display_frame(self, frame_128x32: np.ndarray) -> None:
        pass

    def play_audio(self, wav_path: str) -> None:
        pass

    def set_volume(self, level_u16: int) -> None:
        self.volumes.append(level_u16)

    def play_audio_frames(self, frames: list[bytes]) -> None:
        self.audio_batches.append(frames)

    def set_backpack_light(self, spec: BackpackLightSpec) -> None:
        self.lights.append(spec)


class TestAuthServiceAndAcl(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "auth.db")
        self.db.initialize()
        self.settings = SettingsRepository(self.db)
        self.auth = AuthService(self.db, self.settings, env_access_token=None)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_scrypt_password_hash_and_verify(self) -> None:
        h = hash_password("MiClaveSegura123!")
        self.assertTrue(h.startswith("scrypt$"))
        self.assertTrue(verify_password("MiClaveSegura123!", h))
        self.assertFalse(verify_password("otra_clave_123", h))
        with self.assertRaises(ValueError):
            hash_password("corta")

    def test_bootstrap_admin_once_and_deny_by_default_without_session(self) -> None:
        self.assertTrue(self.auth.needs_initial_setup())
        # Sin token ni sesión, denegación por defecto absoluta.
        self.assertIsNone(self.auth.resolve_session(None))
        self.assertIsNone(self.auth.resolve_bearer_or_env_token(None))
        self.assertIsNone(self.auth.resolve_bearer_or_env_token("cualquier_cosa"))

        token, admin = self.auth.bootstrap_admin(
            username="admin_bitxo",
            display_name="Admin Bitxo",
            password="PasswordSeguro2026!",
            ip_address="192.168.1.50",
        )
        self.assertFalse(self.auth.needs_initial_setup())
        self.assertIn("admin", admin.roles)
        self.assertTrue(admin.has_permission("users:manage"))
        self.assertTrue(admin.has_permission("robot:control"))

        # Un segundo setup queda bloqueado atómicamente.
        with self.assertRaises(PermissionError):
            self.auth.bootstrap_admin(
                username="intruso",
                display_name="Intruso",
                password="PasswordIntruso2026!",
            )

        # La sesión resuelve correctamente y puede revocarse al salir.
        resolved = self.auth.resolve_session(token)
        self.assertIsNotNone(resolved)
        assert resolved is not None
        self.assertEqual(resolved.username, "admin_bitxo")

        self.assertTrue(self.auth.logout_session(token))
        self.assertIsNone(self.auth.resolve_session(token))

    def test_rate_limiting_and_audit_logs(self) -> None:
        self.settings.set("security.login_max_attempts", 3)
        self.settings.set("security.login_window_seconds", 120)
        self.auth.bootstrap_admin(
            username="owner",
            display_name="Owner",
            password="ClaveCorrecta2026!",
        )

        for _ in range(3):
            with self.assertRaises(AuthError):
                self.auth.authenticate_password(
                    username="owner",
                    password="ClaveIncorrecta!",
                    ip_address="10.0.0.99",
                )

        with self.assertRaises(RateLimitError):
            self.auth.authenticate_password(
                username="owner",
                password="ClaveCorrecta2026!",
                ip_address="10.0.0.99",
            )

        audit = self.auth.list_audit_logs(limit=10)
        failed = [e for e in audit if e["event_type"] == "login_failed"]
        self.assertEqual(len(failed), 3)

    def test_rbac_privilege_escalation_and_last_admin_protection(self) -> None:
        _, admin = self.auth.bootstrap_admin(
            username="root_admin",
            display_name="Root",
            password="AdminPassword2026!",
        )

        op = self.auth.create_user(
            username="operador1",
            display_name="Operador",
            password="OperadorPassword2026!",
            role_codes=["operator"],
            actor=admin,
        )
        viewer = self.auth.create_user(
            username="visor1",
            display_name="Visor",
            password="VisorPassword2026!",
            role_codes=["viewer"],
            actor=admin,
        )

        _, op_principal = self.auth.authenticate_password(
            username="operador1", password="OperadorPassword2026!"
        )
        _, viewer_principal = self.auth.authenticate_password(
            username="visor1", password="VisorPassword2026!"
        )

        # Operador no puede escalar privilegios ni gestionar usuarios.
        with self.assertRaises(PermissionDeniedError):
            self.auth.create_user(
                username="otro_admin",
                display_name="Hack",
                password="HackPassword2026!",
                role_codes=["admin"],
                actor=op_principal,
            )
        with self.assertRaises(PermissionDeniedError):
            self.auth.list_audit_logs(actor=viewer_principal)

        # No se puede desactivar ni degradar al último administrador activo.
        assert admin.user_id is not None
        with self.assertRaises(ValueError):
            self.auth.update_user(admin.user_id, is_active=False, actor=admin)
        with self.assertRaises(ValueError):
            self.auth.update_user(admin.user_id, role_codes=["operator"], actor=admin)

        # Desactivar a operador revoca inmediatamente sus sesiones.
        op_token, _ = self.auth.authenticate_password(
            username="operador1", password="OperadorPassword2026!"
        )
        self.assertIsNotNone(self.auth.resolve_session(op_token))
        self.auth.update_user(int(op["id"]), is_active=False, actor=admin)
        self.assertIsNone(self.auth.resolve_session(op_token))
        self.assertEqual(viewer["roles"], ["viewer"])

    def test_origin_validation_prevents_cross_site_websocket_hijacking(self) -> None:
        self.assertTrue(is_origin_allowed(None, "192.168.1.112:8080"))
        self.assertTrue(is_origin_allowed("http://192.168.1.112:8080", "192.168.1.112:8080"))
        self.assertFalse(is_origin_allowed("https://evil.example.com", "192.168.1.112:8080"))
        self.assertTrue(
            is_origin_allowed(
                "https://bitxo.mi-dominio.cl",
                "127.0.0.1:8080",
                extra_allowed_origins=["https://bitxo.mi-dominio.cl"],
            )
        )


class TestWebHubAclEnforcement(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmp.name) / "hub_acl.db")
        self.db.initialize()
        self.settings = SettingsRepository(self.db)
        self.auth = AuthService(self.db, self.settings)
        self.oled_repo = OledExpressionRepository(self.db)
        self.logs = InteractionLogRepository(self.db)
        self.translator = Translator("es-419", strict=True)
        self.spatial_map = SpatialGuardMap(
            cell_size_mm=25.0,
            cliff_margin_mm=45.0,
            sensor_front_offset_mm=32.0,
            repository=SpatialMapRepository(self.db),
        )
        self.guardian = CliffSafetyGuardian(
            settings=self.settings,
            surface_profiles=SurfaceProfileRepository(self.db),
            spatial_map=self.spatial_map,
        )
        self.transport = _StubTransport()
        self.robot = BitxoRobotClient(
            transport=self.transport,
            guardian=self.guardian,
            oled=OledExpressionEngine(self.oled_repo),
            settings=self.settings,
            logs=self.logs,
            translator=self.translator,
        )
        self.hub = BitxoWebHub(
            robot=self.robot,
            settings=self.settings,
            oled_repo=self.oled_repo,
            robot_state_repo=RobotStateRepository(self.db),
            logs=self.logs,
            translator=self.translator,
            auth=self.auth,
        )

    def tearDown(self) -> None:
        self.robot.disconnect()
        self._tmp.cleanup()

    async def test_ws_commands_enforced_by_server_acl(self) -> None:
        self.hub.attach_loop(asyncio.get_running_loop())
        _, admin = self.auth.bootstrap_admin(
            username="admin1", display_name="Admin", password="AdminPassword2026!"
        )
        self.auth.create_user(
            username="op1", display_name="Op", password="OpPassword2026!", role_codes=["operator"], actor=admin
        )
        self.auth.create_user(
            username="view1", display_name="View", password="ViewPassword2026!", role_codes=["viewer"], actor=admin
        )
        _, op_p = self.auth.authenticate_password(username="op1", password="OpPassword2026!")
        _, view_p = self.auth.authenticate_password(username="view1", password="ViewPassword2026!")

        # Sin principal -> denegado por defecto.
        anon = await self.hub.handle_command({"type": "ping"})
        self.assertEqual(anon["type"], "error")
        self.assertEqual(anon["payload"]["code"], "FORBIDDEN")

        # Viewer puede ver snapshot/ping pero NO controlar robot, audio, luces ni settings.
        sub_v = self.hub.register_subscriber("v1", principal=view_p)
        pong = await self.hub.handle_command({"type": "ping"}, subscriber=sub_v)
        self.assertEqual(pong["type"], "pong")
        for blocked_cmd in (
            {"type": "robot_connect"},
            {"type": "set_audio_volume", "payload": {"volume": 80}},
            {"type": "set_backpack_preset", "payload": {"preset": "calm_cyan"}},
            {"type": "update_setting", "payload": {"key": "safety.cliff_margin_mm", "value": 60}},
        ):
            res = await self.hub.handle_command(blocked_cmd, subscriber=sub_v)
            self.assertEqual(res["type"], "error")
            self.assertEqual(res["payload"]["code"], "FORBIDDEN")

        # Operator puede controlar robot, audio y luces, pero NO cambiar settings de sistema.
        sub_op = self.hub.register_subscriber("o1", principal=op_p)
        conn_res = await self.hub.handle_command({"type": "robot_connect"}, subscriber=sub_op)
        self.assertEqual(conn_res["type"], "state_snapshot")

        sfx_res = await self.hub.handle_command(
            {"type": "play_sfx", "payload": {"effect": "happy_chirp"}}, subscriber=sub_op
        )
        self.assertEqual(sfx_res["type"], "ack")
        self.assertGreaterEqual(len(self.transport.audio_batches), 1)

        light_res = await self.hub.handle_command(
            {"type": "set_backpack_preset", "payload": {"preset": "calm_cyan"}}, subscriber=sub_op
        )
        self.assertEqual(light_res["type"], "lights_update")
        self.assertEqual(light_res["payload"]["current"], "calm_cyan")

        denied_setting = await self.hub.handle_command(
            {"type": "update_setting", "payload": {"key": "safety.cliff_margin_mm", "value": 60}},
            subscriber=sub_op,
        )
        self.assertEqual(denied_setting["type"], "error")
        self.assertEqual(denied_setting["payload"]["code"], "FORBIDDEN")

        # Admin sí puede actualizar settings permitidos.
        sub_a = self.hub.register_subscriber("a1", principal=admin)
        ok_setting = await self.hub.handle_command(
            {"type": "update_setting", "payload": {"key": "safety.cliff_margin_mm", "value": 60}},
            subscriber=sub_a,
        )
        self.assertEqual(ok_setting["type"], "state_snapshot")
        self.assertEqual(self.spatial_map.cliff_margin_mm, 60.0)


if __name__ == "__main__":
    unittest.main()
