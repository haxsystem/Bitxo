"""Servicio de autenticación con scrypt, sesiones revocables y ACL dinámico en SQLite."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from bitxo.db.database import Database
from bitxo.db.repositories import SettingsRepository

USERNAME_RE = re.compile(r"^[a-zA-Z0-9._-]{3,32}$")
SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
MIN_PASSWORD_LEN = 8


class AuthError(RuntimeError):
    """Error de autenticación o validación de credenciales."""


class RateLimitError(AuthError):
    """Demasiados intentos fallidos de inicio de sesión dentro de la ventana configurada."""

    def __init__(self, retry_after_s: int) -> None:
        super().__init__(f"Demasiados intentos fallidos. Reintenta en {retry_after_s} s.")
        self.retry_after_s = retry_after_s


class PermissionDeniedError(PermissionError):
    """Acción denegada por falta de capacidad ACL."""

    def __init__(self, permission: str) -> None:
        super().__init__(f"Permiso denegado: se requiere '{permission}'.")
        self.permission = permission


@dataclass(frozen=True)
class AuthPrincipal:
    """Identidad autenticada resuelta en servidor con sus roles y capacidades vigentes."""

    user_id: int | None
    username: str
    display_name: str
    roles: frozenset[str]
    permissions: frozenset[str]
    session_id: int | None = None
    auth_method: str = "session"

    def has_permission(self, permission: str) -> bool:
        return permission in self.permissions

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "user_id": self.user_id,
            "username": self.username,
            "display_name": self.display_name,
            "roles": sorted(self.roles),
            "permissions": sorted(self.permissions),
            "auth_method": self.auth_method,
        }


def hash_password(password: str) -> str:
    """Genera un hash seguro scrypt con sal criptográfica única por contraseña."""
    if len(password) < MIN_PASSWORD_LEN:
        raise ValueError(f"La contraseña debe tener al menos {MIN_PASSWORD_LEN} caracteres.")
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verifica una contraseña contra un hash scrypt en tiempo constante."""
    try:
        parts = stored_hash.split("$")
        if len(parts) != 6 or parts[0] != "scrypt":
            return False
        n_val = int(parts[1])
        r_val = int(parts[2])
        p_val = int(parts[3])
        salt = bytes.fromhex(parts[4])
        expected = bytes.fromhex(parts[5])
    except (ValueError, TypeError):
        return False

    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n_val,
        r=r_val,
        p=p_val,
        dklen=len(expected),
    )
    return hmac.compare_digest(derived, expected)


def _hash_session_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _parse_utc(raw: str) -> datetime:
    return datetime.strptime(raw, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def validate_username(username: str) -> str:
    clean = username.strip()
    if not USERNAME_RE.match(clean):
        raise ValueError(
            "El nombre de usuario debe tener entre 3 y 32 caracteres (letras, números, '.', '_' o '-')."
        )
    return clean


class AuthService:
    """Autoridad única de autenticación, sesiones revocables, ACL y auditoría."""

    def __init__(
        self,
        db: Database,
        settings: SettingsRepository,
        *,
        env_access_token: str | None = None,
    ) -> None:
        self._db = db
        self._settings = settings
        self._env_access_token = (env_access_token or "").strip() or None
        self._rate_lock = threading.Lock()
        self._failed_attempts: dict[str, list[float]] = {}

    def needs_initial_setup(self) -> bool:
        """Retorna True únicamente cuando aún no existe ningún usuario registrado."""
        with self._db.connection() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
        return int(row["cnt"]) == 0 if row is not None else True

    def _record_audit(
        self,
        *,
        event_type: str,
        username: str = "",
        user_id: int | None = None,
        ip_address: str = "",
        success: bool = True,
        detail: str = "",
    ) -> None:
        with self._db.connection() as conn:
            conn.execute(
                """
                INSERT INTO auth_audit_logs (event_type, username, user_id, ip_address, success, detail)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (event_type, username, user_id, ip_address, 1 if success else 0, detail),
            )

    def _check_rate_limit(self, key: str) -> None:
        max_attempts = max(3, self._settings.get_int("security.login_max_attempts"))
        window_s = max(30, self._settings.get_int("security.login_window_seconds"))
        now = time.monotonic()
        with self._rate_lock:
            entries = [ts for ts in self._failed_attempts.get(key, []) if (now - ts) < window_s]
            self._failed_attempts[key] = entries
            if len(entries) >= max_attempts:
                oldest = entries[0]
                retry_after = max(1, int(window_s - (now - oldest)))
                raise RateLimitError(retry_after)

    def _register_failed_attempt(self, key: str) -> None:
        now = time.monotonic()
        with self._rate_lock:
            self._failed_attempts.setdefault(key, []).append(now)

    def _clear_failed_attempts(self, key: str) -> None:
        with self._rate_lock:
            self._failed_attempts.pop(key, None)

    def _load_principal_for_user(
        self,
        conn: Any,
        user_id: int,
        *,
        session_id: int | None = None,
    ) -> AuthPrincipal | None:
        user_row = conn.execute(
            "SELECT id, username, display_name, is_active FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        if user_row is None or not bool(user_row["is_active"]):
            return None

        role_rows = conn.execute(
            """
            SELECT r.code
            FROM roles r
            INNER JOIN user_roles ur ON ur.role_id = r.id
            WHERE ur.user_id = ?
            """,
            (user_id,),
        ).fetchall()
        perm_rows = conn.execute(
            """
            SELECT DISTINCT p.code
            FROM permissions p
            INNER JOIN role_permissions rp ON rp.permission_id = p.id
            INNER JOIN user_roles ur ON ur.role_id = rp.role_id
            WHERE ur.user_id = ?
            """,
            (user_id,),
        ).fetchall()
        return AuthPrincipal(
            user_id=int(user_row["id"]),
            username=str(user_row["username"]),
            display_name=str(user_row["display_name"]),
            roles=frozenset(str(r["code"]) for r in role_rows),
            permissions=frozenset(str(p["code"]) for p in perm_rows),
            session_id=session_id,
            auth_method="session",
        )

    def _create_session_row(
        self,
        conn: Any,
        user_id: int,
        *,
        ip_address: str = "",
        user_agent: str = "",
    ) -> tuple[str, int]:
        ttl_hours = max(1, min(168, self._settings.get_int("security.session_ttl_hours")))
        raw_token = secrets.token_urlsafe(32)
        token_hash = _hash_session_token(raw_token)
        expires_at = _format_utc(_utc_now() + timedelta(hours=ttl_hours))
        cursor = conn.execute(
            """
            INSERT INTO auth_sessions (user_id, token_hash, expires_at, ip_address, user_agent)
            VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, token_hash, expires_at, ip_address[:64], user_agent[:200]),
        )
        return raw_token, int(cursor.lastrowid)

    def bootstrap_admin(
        self,
        *,
        username: str,
        display_name: str,
        password: str,
        ip_address: str = "",
        user_agent: str = "",
    ) -> tuple[str, AuthPrincipal]:
        """Crea el primer administrador de forma atómica si la tabla users está vacía."""
        clean_user = validate_username(username)
        clean_display = display_name.strip() or clean_user
        pw_hash = hash_password(password)

        with self._db.connection() as conn:
            count_row = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
            if count_row is not None and int(count_row["cnt"]) > 0:
                raise PermissionError("La configuración inicial ya fue completada.")

            cursor = conn.execute(
                """
                INSERT INTO users (username, display_name, password_hash, is_active, last_login_at)
                VALUES (?, ?, ?, 1, datetime('now'))
                """,
                (clean_user, clean_display, pw_hash),
            )
            user_id = int(cursor.lastrowid)
            admin_role = conn.execute("SELECT id FROM roles WHERE code = 'admin'").fetchone()
            if admin_role is None:
                raise RuntimeError("Rol 'admin' no sembrado en base de datos.")
            conn.execute(
                "INSERT INTO user_roles (user_id, role_id) VALUES (?, ?)",
                (user_id, int(admin_role["id"])),
            )
            raw_token, session_id = self._create_session_row(
                conn, user_id, ip_address=ip_address, user_agent=user_agent
            )
            principal = self._load_principal_for_user(conn, user_id, session_id=session_id)

        assert principal is not None
        self._record_audit(
            event_type="bootstrap_admin",
            username=clean_user,
            user_id=user_id,
            ip_address=ip_address,
            success=True,
            detail="Primer administrador inicializado.",
        )
        return raw_token, principal

    def authenticate_password(
        self,
        *,
        username: str,
        password: str,
        ip_address: str = "",
        user_agent: str = "",
    ) -> tuple[str, AuthPrincipal]:
        """Autentica por usuario y contraseña, aplicando rate-limit y auditoría."""
        clean_user = username.strip()
        ip_key = f"ip:{ip_address or 'local'}"
        user_key = f"user:{clean_user.lower()}"
        self._check_rate_limit(ip_key)
        self._check_rate_limit(user_key)

        with self._db.connection() as conn:
            row = conn.execute(
                "SELECT id, username, password_hash, is_active FROM users WHERE username = ?",
                (clean_user,),
            ).fetchone()
            if row is None or not bool(row["is_active"]) or not verify_password(
                password, str(row["password_hash"])
            ):
                self._register_failed_attempt(ip_key)
                self._register_failed_attempt(user_key)
                self._record_audit(
                    event_type="login_failed",
                    username=clean_user,
                    user_id=int(row["id"]) if row is not None else None,
                    ip_address=ip_address,
                    success=False,
                    detail="Credenciales inválidas o usuario inactivo.",
                )
                raise AuthError("Usuario o contraseña inválidos.")

            user_id = int(row["id"])
            conn.execute(
                "UPDATE users SET last_login_at = datetime('now'), updated_at = datetime('now') WHERE id = ?",
                (user_id,),
            )
            raw_token, session_id = self._create_session_row(
                conn, user_id, ip_address=ip_address, user_agent=user_agent
            )
            principal = self._load_principal_for_user(conn, user_id, session_id=session_id)

        if principal is None:
            raise AuthError("No fue posible resolver permisos de la cuenta.")

        self._clear_failed_attempts(ip_key)
        self._clear_failed_attempts(user_key)
        self._record_audit(
            event_type="login_success",
            username=principal.username,
            user_id=principal.user_id,
            ip_address=ip_address,
            success=True,
            detail="Sesión creada correctamente.",
        )
        return raw_token, principal

    def resolve_session(self, raw_token: str | None) -> AuthPrincipal | None:
        """Valida una sesión activa desde SQLite con recarga de permisos vigentes."""
        if not raw_token or not raw_token.strip():
            return None
        token_hash = _hash_session_token(raw_token.strip())
        now_dt = _utc_now()
        with self._db.connection() as conn:
            row = conn.execute(
                """
                SELECT id, user_id, expires_at, revoked_at
                FROM auth_sessions
                WHERE token_hash = ?
                """,
                (token_hash,),
            ).fetchone()
            if row is None or row["revoked_at"] is not None:
                return None
            if _parse_utc(str(row["expires_at"])) <= now_dt:
                return None

            session_id = int(row["id"])
            user_id = int(row["user_id"])
            principal = self._load_principal_for_user(conn, user_id, session_id=session_id)
            if principal is None:
                return None
            conn.execute(
                "UPDATE auth_sessions SET last_seen_at = datetime('now') WHERE id = ?",
                (session_id,),
            )
        return principal

    def resolve_bearer_or_env_token(self, provided_token: str | None) -> AuthPrincipal | None:
        """Resuelve un Bearer token como sesión activa o token de entorno explícito.

        Denegación por defecto: si no hay token configurado ni sesión válida, retorna None.
        """
        if not provided_token or not provided_token.strip():
            return None
        clean = provided_token.strip()
        if self._env_access_token and hmac.compare_digest(
            self._env_access_token.encode("utf-8"), clean.encode("utf-8")
        ):
            with self._db.connection() as conn:
                perms = frozenset(
                    str(r["code"])
                    for r in conn.execute("SELECT code FROM permissions").fetchall()
                )
            return AuthPrincipal(
                user_id=None,
                username="api_token",
                display_name="API Token",
                roles=frozenset({"admin"}),
                permissions=perms,
                session_id=None,
                auth_method="env_token",
            )
        return self.resolve_session(clean)

    def logout_session(self, raw_token: str | None, *, ip_address: str = "") -> bool:
        if not raw_token:
            return False
        token_hash = _hash_session_token(raw_token.strip())
        with self._db.connection() as conn:
            row = conn.execute(
                "SELECT id, user_id FROM auth_sessions WHERE token_hash = ? AND revoked_at IS NULL",
                (token_hash,),
            ).fetchone()
            if row is None:
                return False
            conn.execute(
                "UPDATE auth_sessions SET revoked_at = datetime('now') WHERE id = ?",
                (int(row["id"]),),
            )
            user_id = int(row["user_id"])
            user_row = conn.execute("SELECT username FROM users WHERE id = ?", (user_id,)).fetchone()
            username = str(user_row["username"]) if user_row is not None else ""
        self._record_audit(
            event_type="logout",
            username=username,
            user_id=user_id,
            ip_address=ip_address,
            success=True,
            detail="Sesión cerrada y revocada.",
        )
        return True

    def revoke_user_sessions(
        self,
        target_user_id: int,
        *,
        actor: AuthPrincipal | None = None,
        ip_address: str = "",
    ) -> int:
        if actor is not None:
            self.require_permission(actor, "users:manage")
        with self._db.connection() as conn:
            cursor = conn.execute(
                """
                UPDATE auth_sessions
                SET revoked_at = datetime('now')
                WHERE user_id = ? AND revoked_at IS NULL
                """,
                (target_user_id,),
            )
            revoked = int(cursor.rowcount)
        self._record_audit(
            event_type="sessions_revoked",
            username=actor.username if actor else "cli_admin",
            user_id=target_user_id,
            ip_address=ip_address,
            success=True,
            detail=f"Sesiones revocadas: {revoked}.",
        )
        return revoked

    @staticmethod
    def require_permission(principal: AuthPrincipal | None, permission: str) -> None:
        if principal is None or not principal.has_permission(permission):
            raise PermissionDeniedError(permission)

    def create_user(
        self,
        *,
        username: str,
        display_name: str,
        password: str,
        role_codes: list[str],
        actor: AuthPrincipal | None = None,
        ip_address: str = "",
    ) -> dict[str, Any]:
        """Crea un usuario con roles validados (requiere users:manage salvo uso CLI sin actor)."""
        if actor is not None:
            self.require_permission(actor, "users:manage")

        clean_user = validate_username(username)
        clean_display = display_name.strip() or clean_user
        pw_hash = hash_password(password)
        normalized_roles = sorted({str(r).strip().lower() for r in role_codes if str(r).strip()})
        if not normalized_roles:
            raise ValueError("Debe asignarse al menos un rol al usuario.")

        with self._db.connection() as conn:
            role_ids: list[int] = []
            for code in normalized_roles:
                role_row = conn.execute("SELECT id FROM roles WHERE code = ?", (code,)).fetchone()
                if role_row is None:
                    raise ValueError(f"Rol desconocido: '{code}'.")
                role_ids.append(int(role_row["id"]))

            existing = conn.execute(
                "SELECT id FROM users WHERE username = ?", (clean_user,)
            ).fetchone()
            if existing is not None:
                raise ValueError(f"El usuario '{clean_user}' ya existe.")

            cursor = conn.execute(
                """
                INSERT INTO users (username, display_name, password_hash, is_active)
                VALUES (?, ?, ?, 1)
                """,
                (clean_user, clean_display, pw_hash),
            )
            user_id = int(cursor.lastrowid)
            for rid in role_ids:
                conn.execute(
                    "INSERT INTO user_roles (user_id, role_id) VALUES (?, ?)",
                    (user_id, rid),
                )

        self._record_audit(
            event_type="user_created",
            username=clean_user,
            user_id=user_id,
            ip_address=ip_address,
            success=True,
            detail=f"Roles={normalized_roles} por={actor.username if actor else 'cli_admin'}",
        )
        return {
            "id": user_id,
            "username": clean_user,
            "display_name": clean_display,
            "roles": normalized_roles,
            "is_active": True,
        }

    def update_user(
        self,
        target_user_id: int,
        *,
        role_codes: list[str] | None = None,
        is_active: bool | None = None,
        new_password: str | None = None,
        actor: AuthPrincipal | None = None,
        ip_address: str = "",
    ) -> dict[str, Any]:
        """Actualiza roles, estado o contraseña impidiendo dejar el sistema sin administrador."""
        if actor is not None:
            self.require_permission(actor, "users:manage")

        with self._db.connection() as conn:
            user_row = conn.execute(
                "SELECT id, username, display_name, is_active FROM users WHERE id = ?",
                (target_user_id,),
            ).fetchone()
            if user_row is None:
                raise KeyError(f"Usuario {target_user_id} no encontrado.")

            current_roles = {
                str(r["code"])
                for r in conn.execute(
                    """
                    SELECT r.code FROM roles r
                    INNER JOIN user_roles ur ON ur.role_id = r.id
                    WHERE ur.user_id = ?
                    """,
                    (target_user_id,),
                ).fetchall()
            }
            next_active = bool(user_row["is_active"]) if is_active is None else bool(is_active)
            next_roles = (
                current_roles
                if role_codes is None
                else {str(r).strip().lower() for r in role_codes if str(r).strip()}
            )
            if not next_roles:
                raise ValueError("El usuario debe mantener al menos un rol.")

            # Protección anti-lockout: nunca desactivar o degradar al último admin activo.
            losing_admin = ("admin" in current_roles and bool(user_row["is_active"])) and (
                not next_active or "admin" not in next_roles
            )
            if losing_admin:
                other_admins = conn.execute(
                    """
                    SELECT COUNT(DISTINCT u.id) AS cnt
                    FROM users u
                    INNER JOIN user_roles ur ON ur.user_id = u.id
                    INNER JOIN roles r ON r.id = ur.role_id
                    WHERE r.code = 'admin' AND u.is_active = 1 AND u.id != ?
                    """,
                    (target_user_id,),
                ).fetchone()
                if other_admins is None or int(other_admins["cnt"]) == 0:
                    raise ValueError(
                        "No se puede desactivar ni quitar privilegios al último administrador activo."
                    )

            if role_codes is not None:
                role_ids: list[int] = []
                for code in sorted(next_roles):
                    role_row = conn.execute(
                        "SELECT id FROM roles WHERE code = ?", (code,)
                    ).fetchone()
                    if role_row is None:
                        raise ValueError(f"Rol desconocido: '{code}'.")
                    role_ids.append(int(role_row["id"]))
                conn.execute("DELETE FROM user_roles WHERE user_id = ?", (target_user_id,))
                for rid in role_ids:
                    conn.execute(
                        "INSERT INTO user_roles (user_id, role_id) VALUES (?, ?)",
                        (target_user_id, rid),
                    )

            if is_active is not None:
                conn.execute(
                    "UPDATE users SET is_active = ?, updated_at = datetime('now') WHERE id = ?",
                    (1 if next_active else 0, target_user_id),
                )

            if new_password is not None:
                pw_hash = hash_password(new_password)
                conn.execute(
                    "UPDATE users SET password_hash = ?, updated_at = datetime('now') WHERE id = ?",
                    (pw_hash, target_user_id),
                )

            if not next_active or new_password is not None:
                conn.execute(
                    "UPDATE auth_sessions SET revoked_at = datetime('now') WHERE user_id = ? AND revoked_at IS NULL",
                    (target_user_id,),
                )

        self._record_audit(
            event_type="user_updated",
            username=str(user_row["username"]),
            user_id=target_user_id,
            ip_address=ip_address,
            success=True,
            detail=f"active={next_active} roles={sorted(next_roles)} por={actor.username if actor else 'cli_admin'}",
        )
        return {
            "id": target_user_id,
            "username": str(user_row["username"]),
            "display_name": str(user_row["display_name"]),
            "roles": sorted(next_roles),
            "is_active": next_active,
        }

    def list_users(self, *, actor: AuthPrincipal | None = None) -> list[dict[str, Any]]:
        if actor is not None:
            self.require_permission(actor, "users:manage")
        with self._db.connection() as conn:
            rows = conn.execute(
                """
                SELECT id, username, display_name, is_active, created_at, last_login_at
                FROM users
                ORDER BY id ASC
                """
            ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                uid = int(row["id"])
                roles = [
                    str(r["code"])
                    for r in conn.execute(
                        """
                        SELECT r.code FROM roles r
                        INNER JOIN user_roles ur ON ur.role_id = r.id
                        WHERE ur.user_id = ?
                        ORDER BY r.code
                        """,
                        (uid,),
                    ).fetchall()
                ]
                result.append(
                    {
                        "id": uid,
                        "username": str(row["username"]),
                        "display_name": str(row["display_name"]),
                        "is_active": bool(row["is_active"]),
                        "roles": roles,
                        "created_at": str(row["created_at"]),
                        "last_login_at": row["last_login_at"],
                    }
                )
        return result

    def list_roles(self) -> list[dict[str, Any]]:
        with self._db.connection() as conn:
            rows = conn.execute(
                "SELECT id, code, name_key, description_key FROM roles ORDER BY id ASC"
            ).fetchall()
            roles: list[dict[str, Any]] = []
            for row in rows:
                rid = int(row["id"])
                perms = [
                    str(p["code"])
                    for p in conn.execute(
                        """
                        SELECT p.code FROM permissions p
                        INNER JOIN role_permissions rp ON rp.permission_id = p.id
                        WHERE rp.role_id = ?
                        ORDER BY p.code
                        """,
                        (rid,),
                    ).fetchall()
                ]
                roles.append(
                    {
                        "code": str(row["code"]),
                        "name_key": str(row["name_key"]),
                        "description_key": str(row["description_key"]),
                        "permissions": perms,
                    }
                )
        return roles

    def list_audit_logs(
        self,
        *,
        actor: AuthPrincipal | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        if actor is not None:
            self.require_permission(actor, "audit:view")
        with self._db.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM auth_audit_logs ORDER BY id DESC LIMIT ?",
                (max(1, min(200, int(limit))),),
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "event_type": str(r["event_type"]),
                "username": str(r["username"]),
                "user_id": r["user_id"],
                "ip_address": str(r["ip_address"]),
                "success": bool(r["success"]),
                "detail": str(r["detail"]),
                "created_at": str(r["created_at"]),
            }
            for r in rows
        ]
