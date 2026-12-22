"""Aplicación FastAPI + WebSocket para el panel de control en vivo de Bitxo."""

import asyncio
import json
import logging
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from bitxo.config import RuntimeConfig
from bitxo.i18n import Translator, resolve_locale
from bitxo.robot import RobotConnectionError
from bitxo.web.hub import BitxoWebHub, SubscriberChannel
from bitxo.web.protocol import verify_access_token

LOGGER = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "static"


def _extract_token(query_token: str | None, auth_header: str | None) -> str | None:
    if query_token:
        return query_token
    if auth_header and auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return None


def create_app(
    *,
    hub: BitxoWebHub,
    runtime: RuntimeConfig,
    translator: Translator,
    auto_connect_robot: bool = True,
    enable_camera_on_connect: bool = True,
) -> Any:
    """Construye la app FastAPI con endpoints REST mínimos y canal WebSocket obligatorio."""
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
                # Estado degradado explícito: el panel arranca para diagnóstico y reconexión manual.
                LOGGER.warning(translator.t("robot.connect.failed", reason=str(exc)))
        try:
            yield
        finally:
            await asyncio.to_thread(hub.robot.disconnect)

    app = FastAPI(title="Bitxo Web Console", version="0.2.0", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def _require_http_auth(request: Request) -> None:
        token = _extract_token(
            request.query_params.get("token"),
            request.headers.get("authorization"),
        )
        if not verify_access_token(runtime.access_token, token):
            raise HTTPException(
                status_code=401,
                detail={
                    "code": "UNAUTHORIZED",
                    "message": translator.t("web.auth.unauthorized"),
                },
            )

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/health")
    async def health() -> JSONResponse:
        profile = hub.robot.guardian.active_profile
        return JSONResponse(
            {
                "status": "ok" if hub.robot.connected else "degraded_robot_offline",
                "robot_connected": hub.robot.connected,
                "active_surface": profile.name if profile else None,
                "surface_usable": profile.min_contrast_ok if profile else False,
                "ws_clients": hub.subscriber_count,
                "auth_required": bool(runtime.access_token),
            }
        )

    @app.get("/api/i18n/{locale_code}")
    async def get_i18n_catalog(locale_code: str) -> JSONResponse:
        resolved = resolve_locale(locale_code)
        return JSONResponse({"locale": resolved, "messages": translator.catalog(resolved)})

    @app.get("/api/snapshot")
    async def get_snapshot(request: Request, locale: str | None = None) -> JSONResponse:
        _require_http_auth(request)
        return JSONResponse(hub.build_snapshot_payload(locale))

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        token = _extract_token(
            websocket.query_params.get("token"),
            websocket.headers.get("authorization"),
        )
        if not verify_access_token(runtime.access_token, token):
            LOGGER.warning("Conexión WebSocket rechazada: token ausente o inválido.")
            await websocket.close(code=4401, reason="UNAUTHORIZED")
            return

        req_locale = resolve_locale(websocket.query_params.get("locale") or runtime.locale)
        await websocket.accept()

        sub_id = uuid.uuid4().hex[:10]
        channel: SubscriberChannel = hub.register_subscriber(sub_id, locale=req_locale)
        send_lock = asyncio.Lock()

        async def _safe_send(message: dict[str, Any]) -> None:
            # Serializa todos los envíos ASGI para evitar carreras o bloqueos en WebSocket.
            async with send_lock:
                await websocket.send_json(message)

        await _safe_send(hub.build_snapshot_envelope(req_locale))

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

        async def _dispatch_command(data: dict[str, Any]) -> None:
            try:
                response = await hub.handle_command(data, subscriber=channel)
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
                # Despacha sin bloquear la lectura de nuevos mensajes (ej. STOP o ping).
                cmd_task = asyncio.create_task(_dispatch_command(data))
                inflight_tasks.add(cmd_task)
                cmd_task.add_done_callback(inflight_tasks.discard)

        tasks = [
            asyncio.create_task(_send_events(), name=f"ws_events_{sub_id}"),
            asyncio.create_task(_send_camera(), name=f"ws_camera_{sub_id}"),
            asyncio.create_task(_receive_commands(), name=f"ws_recv_{sub_id}"),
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
