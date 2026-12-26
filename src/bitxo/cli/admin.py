"""CLI administrativa de seguridad para gestionar usuarios y sesiones de Bitxo."""

from __future__ import annotations

import argparse
import getpass
import sys

from bitxo.auth import AuthService
from bitxo.config import load_runtime_config
from bitxo.db import Database, SettingsRepository


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bitxo-admin",
        description="Administración de usuarios, roles y sesiones de seguridad para Bitxo.",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    p_create = sub.add_parser("create-user", help="Crea un usuario nuevo con rol asignado.")
    p_create.add_argument("--username", required=True, help="Nombre de usuario (3-32 caracteres).")
    p_create.add_argument("--display-name", default="", help="Nombre visible opcional.")
    p_create.add_argument(
        "--role",
        action="append",
        dest="roles",
        default=None,
        help="Rol a asignar (admin, operator, viewer). Repetible.",
    )
    p_create.add_argument(
        "--password",
        default=None,
        help="Contraseña (si se omite, se solicita de forma segura sin eco).",
    )

    p_reset = sub.add_parser("reset-password", help="Restablece la contraseña y revoca sesiones.")
    p_reset.add_argument("--username", required=True, help="Usuario objetivo.")
    p_reset.add_argument("--password", default=None, help="Nueva contraseña opcional.")

    sub.add_parser("list-users", help="Lista usuarios registrados y sus roles.")

    p_revoke = sub.add_parser("revoke-sessions", help="Revoca todas las sesiones activas de un usuario.")
    p_revoke.add_argument("--username", required=True, help="Usuario objetivo.")
    return parser


def _prompt_password() -> str:
    pw1 = getpass.getpass("Contraseña (mínimo 8 caracteres): ")
    pw2 = getpass.getpass("Confirmar contraseña: ")
    if pw1 != pw2:
        raise ValueError("Las contraseñas no coinciden.")
    return pw1


def _find_user_id(auth: AuthService, username: str) -> int:
    for user in auth.list_users():
        if user["username"].lower() == username.strip().lower():
            return int(user["id"])
    raise KeyError(f"Usuario '{username}' no encontrado.")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    runtime = load_runtime_config()
    db = Database(runtime.db_path)
    db.initialize()
    auth = AuthService(db, SettingsRepository(db), env_access_token=runtime.access_token)

    try:
        if args.action == "create-user":
            password = args.password if args.password is not None else _prompt_password()
            roles = args.roles or ["admin"]
            created = auth.create_user(
                username=args.username,
                display_name=args.display_name or args.username,
                password=password,
                role_codes=roles,
            )
            print(
                f"Usuario creado: {created['username']} (roles: {', '.join(created['roles'])})"
            )
            return 0

        if args.action == "reset-password":
            uid = _find_user_id(auth, args.username)
            password = args.password if args.password is not None else _prompt_password()
            auth.update_user(uid, new_password=password)
            print(f"Contraseña actualizada y sesiones revocadas para '{args.username}'.")
            return 0

        if args.action == "list-users":
            users = auth.list_users()
            if not users:
                print("No hay usuarios registrados (setup inicial pendiente).")
                return 0
            for u in users:
                status = "activo" if u["is_active"] else "inactivo"
                print(
                    f"#{u['id']} {u['username']} ({u['display_name']}) "
                    f"[{', '.join(u['roles'])}] - {status}"
                )
            return 0

        if args.action == "revoke-sessions":
            uid = _find_user_id(auth, args.username)
            count = auth.revoke_user_sessions(uid)
            print(f"Sesiones revocadas para '{args.username}': {count}")
            return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
