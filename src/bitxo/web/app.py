"""Aplicación FastAPI + WebSocket con autenticación obligatoria y ACL en servidor."""

import asyncio
import json
import logging
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from bitxo.auth import AuthError, AuthPrincipal, AuthService, PermissionDeniedError, RateLimitError
from bitxo.config import RuntimeConfig
from bitxo.i18n import Translator, resolve_locale
from bitxo.robot import RobotConnectionError
from bitxo.web.hub import BitxoWebHub, SubscriberChannel
from bitxo.web.protocol import SESSION_COOKIE_NAME, is_origin_allowed

LOGGER = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "static"


def _extract_bearer_token(query_token: str | None, auth_header: str | None) -> str | None:
    if query_token:
        return query_token.strip()
    if auth_header and auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return None


def _client_ip(request_or_ws: Any) -> str:
    forwarded = request_or_ws.headers.get("x-forwarded-for")
    if forwarded:
        return str(forwarded).split(",")[0].strip()
    client = getattr(request_or_ws, "client", None)
    return str(client.host) if client and getattr(client, "host", None) else "unknown"


def _is_secure_request(request: Any) -> bool:
    proto = str(request.headers.get("x-forwarded-proto", "")).lower()
    return proto == "https" or str(request.url.scheme).lower() == "https"


def create_app(
    *,
    hub: BitxoWebHub,
    auth: AuthService,
    runtime: RuntimeConfig,
    translator: Translator,
    auto_connect_robot: bool = True,
    enable_camera_on_connect: bool = True,
) -> Any:
    """Construye la app FastAPI con denegación por defecto, ACL en servidor y WebSocket seguro."""
    try:
        from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
        from fastapi.responses import FileResponse, JSONResponse
        from fastapi.staticfiles import StaticFiles
    except ImportError as exc:
        raise ImportError(translator.t("web.server.dependencies_missing")) from exc

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        hub.attach_loop(asyncio.get_running_loop())
        if auto_connect_robot:
            try:
                await asyncio.to_thread(
                    hub.robot.connect,
                    None,
                    enable_camera=enable_camera_on_connect,
                    enable_watchdog=True,
                )
                LOGGER.info(translator.t("robot.connect.success"))
            except RobotConnectionError as exc:
                LOGGER.warning(translator.t("robot.connect.failed", reason=str(exc)))
        if hub.autonomy is not None:
            hub.autonomy.start()
        try:
            yield
        finally:
            if hub.autonomy is not None:
                await asyncio.to_thread(hub.autonomy.stop)
            await asyncio.to_thread(hub.robot.disconnect)

    app = FastAPI(title="Bitxo Web Console", version="0.3.0", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next: Any) -> Any:
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; "
            "style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self' ws: wss:"
        )
        return response

    def _resolve_http_principal(request: Request) -> AuthPrincipal | None:
        cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
        if cookie_token:
            principal = auth.resolve_session(cookie_token)
            if principal is not None:
                return principal
        bearer = _extract_bearer_token(
            request.query_params.get("token"),
            request.headers.get("authorization"),
        )
        return auth.resolve_bearer_or_env_token(bearer)

    def _require_http_permission(request: Request, permission: str) -> AuthPrincipal:
        principal = _resolve_http_principal(request)
        if principal is None:
            raise HTTPException(
                status_code=401,
                detail={
                    "code": "UNAUTHORIZED",
                    "message": translator.t("web.auth.unauthorized"),
                },
            )
        if not principal.has_permission(permission):
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "FORBIDDEN",
                    "message": translator.t("web.auth.forbidden", permission=permission),
                },
            )
        return principal

    def _set_session_cookie(response: JSONResponse, raw_token: str, request: Request) -> None:
        ttl_hours = max(1, min(168, hub.settings.get_int("security.session_ttl_hours")))
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=raw_token,
            httponly=True,
            samesite="strict",
            secure=_is_secure_request(request),
            max_age=ttl_hours * 3600,
            path="/",
        )

    @app.get("/")
    async def index() -> FileResponse:
        # Sirve solo la carcasa estática; sin datos ni WebSocket hasta iniciar sesión.
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/health")
    async def health(request: Request) -> JSONResponse:
        principal = _resolve_http_principal(request)
        if principal is None or not principal.has_permission("panel:view"):
            return JSONResponse({"status": "ok"})
        profile = hub.robot.guardian.active_profile
        return JSONResponse(
            {
                "status": "ok" if hub.robot.connected else "degraded_robot_offline",
                "robot_connected": hub.robot.connected,
                "active_surface": profile.name if profile else None,
                "surface_usable": profile.min_contrast_ok if profile else False,
                "ws_clients": hub.subscriber_count,
                "auth_required": True,
            }
        )

    @app.get("/api/i18n/{locale_code}")
    async def get_i18n_catalog(locale_code: str) -> JSONResponse:
        resolved = resolve_locale(locale_code)
        return JSONResponse({"locale": resolved, "messages": translator.catalog(resolved)})

    @app.get("/api/auth/status")
    async def auth_status(request: Request) -> JSONResponse:
        principal = _resolve_http_principal(request)
        return JSONResponse(
            {
                "authenticated": principal is not None,
                "needs_setup": auth.needs_initial_setup(),
                "user": principal.to_public_dict() if principal is not None else None,
            }
        )

    @app.post("/api/auth/setup")
    async def auth_setup(request: Request) -> JSONResponse:
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail={"code": "INVALID_BODY", "message": "JSON inválido."})
        try:
            raw_token, principal = auth.bootstrap_admin(
                username=str(body.get("username", "")),
                display_name=str(body.get("display_name", "")),
                password=str(body.get("password", "")),
                ip_address=_client_ip(request),
                user_agent=str(request.headers.get("user-agent", "")),
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail={"code": "SETUP_COMPLETED", "message": str(exc)}) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "VALIDATION_ERROR", "message": str(exc)}) from exc

        res = JSONResponse({"authenticated": True, "user": principal.to_public_dict()})
        _set_session_cookie(res, raw_token, request)
        return res

    @app.post("/api/auth/login")
    async def auth_login(request: Request) -> JSONResponse:
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail={"code": "INVALID_BODY", "message": "JSON inválido."})
        try:
            raw_token, principal = auth.authenticate_password(
                username=str(body.get("username", "")),
                password=str(body.get("password", "")),
                ip_address=_client_ip(request),
                user_agent=str(request.headers.get("user-agent", "")),
            )
        except RateLimitError as exc:
            raise HTTPException(
                status_code=429,
                detail={"code": "RATE_LIMITED", "message": str(exc), "retry_after_s": exc.retry_after_s},
            ) from exc
        except AuthError as exc:
            raise HTTPException(
                status_code=401,
                detail={"code": "INVALID_CREDENTIALS", "message": translator.t("web.auth.invalid_credentials")},
            ) from exc

        res = JSONResponse({"authenticated": True, "user": principal.to_public_dict()})
        _set_session_cookie(res, raw_token, request)
        return res

    @app.post("/api/auth/logout")
    async def auth_logout(request: Request) -> JSONResponse:
        cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
        principal = _resolve_http_principal(request)
        if cookie_token:
            auth.logout_session(cookie_token, ip_address=_client_ip(request))
        if principal is not None and principal.session_id is not None:
            hub.disconnect_user_sessions(session_id=principal.session_id)
        res = JSONResponse({"authenticated": False})
        res.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        return res

    @app.get("/api/snapshot")
    async def get_snapshot(request: Request, locale: str | None = None) -> JSONResponse:
        principal = _require_http_permission(request, "panel:view")
        return JSONResponse(hub.build_snapshot_payload(locale, principal=principal))

    @app.get("/api/users")
    async def list_users(request: Request) -> JSONResponse:
        principal = _require_http_permission(request, "users:manage")
        return JSONResponse({"users": auth.list_users(actor=principal), "roles": auth.list_roles()})

    @app.post("/api/users")
    async def create_user_endpoint(request: Request) -> JSONResponse:
        principal = _require_http_permission(request, "users:manage")
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail={"code": "INVALID_BODY", "message": "JSON inválido."})
        try:
            created = auth.create_user(
                username=str(body.get("username", "")),
                display_name=str(body.get("display_name", "")),
                password=str(body.get("password", "")),
                role_codes=list(body.get("roles", ["viewer"])),
                actor=principal,
                ip_address=_client_ip(request),
            )
        except PermissionDeniedError as exc:
            raise HTTPException(status_code=403, detail={"code": "FORBIDDEN", "message": str(exc)}) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "VALIDATION_ERROR", "message": str(exc)}) from exc
        return JSONResponse({"user": created}, status_code=201)

    @app.patch("/api/users/{user_id}")
    async def update_user_endpoint(user_id: int, request: Request) -> JSONResponse:
        principal = _require_http_permission(request, "users:manage")
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail={"code": "INVALID_BODY", "message": "JSON inválido."})
        try:
            updated = auth.update_user(
                user_id,
                role_codes=list(body["roles"]) if "roles" in body else None,
                is_active=bool(body["is_active"]) if "is_active" in body else None,
                new_password=str(body["password"]) if body.get("password") else None,
                actor=principal,
                ip_address=_client_ip(request),
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND", "message": str(exc)}) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail={"code": "VALIDATION_ERROR", "message": str(exc)}) from exc

        if not updated["is_active"] or body.get("password"):
            hub.disconnect_user_sessions(user_id=user_id)
        return JSONResponse({"user": updated})

    @app.post("/api/users/{user_id}/revoke-sessions")
    async def revoke_user_sessions_endpoint(user_id: int, request: Request) -> JSONResponse:
        principal = _require_http_permission(request, "users:manage")
        revoked = auth.revoke_user_sessions(user_id, actor=principal, ip_address=_client_ip(request))
        ws_closed = hub.disconnect_user_sessions(user_id=user_id)
        return JSONResponse({"revoked_sessions": revoked, "ws_closed": ws_closed})

    @app.get("/api/audit")
    async def list_audit(request: Request, limit: int = 30) -> JSONResponse:
        principal = _require_http_permission(request, "audit:view")
        return JSONResponse({"events": auth.list_audit_logs(actor=principal, limit=limit)})

    @app.get("/api/autonomy/state")
    async def autonomy_state_endpoint(request: Request) -> JSONResponse:
        _require_http_permission(request, "panel:view")
        if hub.autonomy is None:
            return JSONResponse({"autonomy": None})
        return JSONResponse({"autonomy": hub.autonomy.build_state_payload()})

    @app.get("/api/autonomy/episodes")
    async def autonomy_episodes_endpoint(request: Request, limit: int = 25) -> JSONResponse:
        _require_http_permission(request, "panel:view")
        if hub.autonomy is None:
            return JSONResponse({"episodes": []})
        records = hub.autonomy.episodes_repo.recent(limit=limit)
        return JSONResponse(
            {"episodes": [hub.autonomy.serialize_episode(r) for r in records]}
        )

    @app.get("/api/autonomy/telemetry")
    async def autonomy_telemetry_endpoint(request: Request, limit: int = 60) -> JSONResponse:
        _require_http_permission(request, "panel:view")
        if hub.autonomy is None:
            return JSONResponse({"samples": []})
        return JSONResponse({"samples": hub.autonomy.telemetry_repo.recent(limit=limit)})

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        extra_origins = hub.settings.get("security.allowed_origins")
        if not isinstance(extra_origins, list):
            extra_origins = []
        if not is_origin_allowed(
            websocket.headers.get("origin"),
            websocket.headers.get("host"),
            extra_origins,
        ):
            LOGGER.warning("Conexión WebSocket rechazada por Origin no permitido: %s", websocket.headers.get("origin"))
            await websocket.close(code=4403, reason="ORIGIN_FORBIDDEN")
            return

        cookie_token = websocket.cookies.get(SESSION_COOKIE_NAME)
        bearer_token = _extract_bearer_token(
            websocket.query_params.get("token"),
            websocket.headers.get("authorization"),
        )
        raw_token = cookie_token or bearer_token
        principal = (
            auth.resolve_session(cookie_token)
            if cookie_token
            else auth.resolve_bearer_or_env_token(bearer_token)
        )
        if principal is None:
            LOGGER.warning("Conexión WebSocket rechazada: sesión o token inválido.")
            await websocket.close(code=4401, reason="UNAUTHORIZED")
            return
        if not principal.has_permission("panel:view"):
            await websocket.close(code=4403, reason="FORBIDDEN")
            return

        req_locale = resolve_locale(websocket.query_params.get("locale") or runtime.locale)
        await websocket.accept()

        sub_id = uuid.uuid4().hex[:10]
        channel: SubscriberChannel = hub.register_subscriber(
            sub_id, locale=req_locale, principal=principal
        )
        send_lock = asyncio.Lock()

        async def _safe_send(message: dict[str, Any]) -> None:
            async with send_lock:
                await websocket.send_json(message)

        await _safe_send(hub.build_snapshot_envelope(req_locale, principal=principal))

        async def _send_events() -> None:
            while True:
                msg = await channel.event_queue.get()
                await _safe_send(msg)

        async def _send_camera() -> None:
            while True:
                await channel.camera_ready.wait()
                frame_msg = channel.pop_camera()
                if frame_msg is not None:
                    await _safe_send(frame_msg)

        async def _watch_revocation() -> None:
            await channel.close_event.wait()
            await websocket.close(code=4401, reason="SESSION_REVOKED")

        async def _dispatch_command(data: dict[str, Any]) -> None:
            try:
                # Re-valida sesión y permisos vigentes desde SQLite antes de cada comando.
                fresh_principal = (
                    auth.resolve_session(raw_token)
                    if principal.auth_method == "session"
                    else auth.resolve_bearer_or_env_token(raw_token)
                )
                if fresh_principal is None:
                    await websocket.close(code=4401, reason="SESSION_EXPIRED")
                    return
                channel.principal = fresh_principal

                response = await hub.handle_command(
                    data, subscriber=channel, principal=fresh_principal
                )
                if response["type"] in ("pong", "ack", "error", "state_snapshot"):
                    if response["type"] != "state_snapshot" or data.get("type") in (
                        "request_snapshot",
                        "set_locale",
                    ):
                        await _safe_send(response)
            except WebSocketDisconnect:
                raise
            except Exception as exc:
                LOGGER.warning("Error ejecutando comando WebSocket '%s': %s", data.get("type"), exc)
                await _safe_send(hub._error_envelope("COMMAND_ERROR", str(exc)))

        inflight_tasks: set[asyncio.Task[Any]] = set()

        async def _receive_commands() -> None:
            while True:
                raw_text = await websocket.receive_text()
                try:
                    data = json.loads(raw_text)
                except json.JSONDecodeError:
                    await _safe_send(
                        hub._error_envelope("INVALID_JSON", "JSON inválido en mensaje WebSocket.")
                    )
                    continue
                if not isinstance(data, dict):
                    await _safe_send(
                        hub._error_envelope("INVALID_PAYLOAD", "El mensaje debe ser un objeto JSON.")
                    )
                    continue
                cmd_task = asyncio.create_task(_dispatch_command(data))
                inflight_tasks.add(cmd_task)
                cmd_task.add_done_callback(inflight_tasks.discard)

        tasks = [
            asyncio.create_task(_send_events(), name=f"ws_events_{sub_id}"),
            asyncio.create_task(_send_camera(), name=f"ws_camera_{sub_id}"),
            asyncio.create_task(_receive_commands(), name=f"ws_recv_{sub_id}"),
            asyncio.create_task(_watch_revocation(), name=f"ws_revoke_{sub_id}"),
        ]
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in done:
                exc = task.exception()
                if exc is not None and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                    LOGGER.warning("Cierre inesperado WebSocket %s: %s", sub_id, exc)
        except WebSocketDisconnect:
            pass
        finally:
            for task in list(inflight_tasks):
                if not task.done():
                    task.cancel()
            for task in tasks:
                if not task.done():
                    task.cancel()
            hub.unregister_subscriber(sub_id)

    return app
