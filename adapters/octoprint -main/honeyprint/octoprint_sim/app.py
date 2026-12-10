"""
OctoPrint Web Application - Main aiohttp application.

Serves the OctoPrint-like web interface and REST API.
This is the primary exposed attack surface of HoneyPrint.
"""

import os
import logging
import asyncio
import json
import time
from pathlib import Path
from aiohttp import web

from .api_routes import job_snapshot, setup_api_routes
from .auth import OctoPrintAuth
from ..analyst.dashboard import setup_analyst_routes

logger = logging.getLogger("honeyprint.web")

TEMPLATE_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"


async def index_handler(request: web.Request) -> web.Response:
    """Serve the main OctoPrint page."""
    auth = request.app.get("auth")
    if auth and auth.auth_enabled and not auth.check_request(request):
        # Serve login page
        login_path = TEMPLATE_DIR / "login.html"
        return web.FileResponse(login_path)

    index_path = TEMPLATE_DIR / "index.html"
    return web.FileResponse(index_path)


UI_ACTIONS = frozenset(("click", "double_click", "context_menu", "change", "input", "submit",
                        "file_select", "file_drop", "page_view", "navigate", "page_leave"))
UI_FIELDS = {"action", "control", "page", "element", "from", "filename", "size_bytes"}


def _ui_text(value, limit):
    return (isinstance(value, str) and 1 <= len(value) <= limit
            and not any(ord(c) < 32 or 0xd800 <= ord(c) <= 0xdfff for c in value))


def _ui_observation(data):
    """Same rules as telemetry/ui_capture.py (this app runs in a container without it)."""
    if not isinstance(data, dict) or not set(data) <= UI_FIELDS:
        raise ValueError("Invalid UI action")
    action, control, page = (data.get(key) for key in ("action", "control", "page"))
    if (not isinstance(action, str) or action not in UI_ACTIONS or not _ui_text(control, 120)
            or not _ui_text(page, 160) or not page.startswith("/")):
        raise ValueError("Invalid UI action")
    event = {"action": action, "control": control, "page": page}
    if "element" in data:
        if not _ui_text(data["element"], 40):
            raise ValueError("Invalid UI element")
        event["element"] = data["element"]
    if "from" in data:
        if action != "navigate" or not _ui_text(data["from"], 160) or not data["from"].startswith("/"):
            raise ValueError("Invalid navigation origin")
        event["from"] = data["from"]
    if action in ("file_select", "file_drop"):
        name, size = data.get("filename"), data.get("size_bytes")
        if (not _ui_text(name, 240) or "/" in name or "\\" in name or "\x7f" in name
                or type(size) is not int or size < 0):
            raise ValueError("Invalid selected file")
        event.update(filename=name, size_bytes=size)
    elif set(data) & {"filename", "size_bytes"}:
        raise ValueError("Unexpected UI fields")
    return event


async def ui_interaction_handler(request: web.Request) -> web.Response:
    """Record a browser action reported by static/js/vendor.bundle.js (no login needed)."""
    host = request.headers.get("Host", "")
    origin = request.headers.get("Origin")
    try:
        length = int(request.headers.get("Content-Length", "0"))
        if (request.content_type != "application/json" or not 1 <= length <= 4096
                or (origin and origin not in {f"http://{host}", f"https://{host}"})):
            raise ValueError("Invalid UI capture request")
        event = _ui_observation(json.loads(await request.read()))
    except (ValueError, TypeError, RecursionError):
        return web.json_response({"error": "Invalid UI capture request"}, status=400)
    log_cb = request.app.get("log_callback")
    if log_cb:
        log_cb("ui_interaction", event)
    return web.json_response({})


async def terminal_handler(request: web.Request) -> web.Response:
    """Direct terminal G-code endpoint (non-standard, for web UI)."""
    auth = request.app.get("auth")
    if auth and not auth.check_request(request):
        return web.json_response({"error": "Unauthorized"}, status=403)

    data = await request.json()
    command = data.get("command", "")

    # Log the interaction
    log_cb = request.app.get("log_callback")
    if log_cb:
        log_cb("terminal_command", {
            "command": command,
            "ip": request.remote or "unknown",
            "user_agent": request.headers.get("User-Agent", ""),
            "timestamp": time.time(),
        })

    firmware = request.app.get("firmware")
    if firmware:
        telemetry = request.app.get("telemetry")
        if telemetry:
            telemetry.record("terminal_command", {
                "command": command,
                "source": "octoprint_terminal",
                "ip": request.remote or "unknown",
            })
        response = await firmware.process_command(command)
        return web.json_response({"response": response})

    return web.json_response({"response": "ok"})


async def websocket_handler(request: web.Request) -> web.WebSocketResponse:
    """WebSocket endpoint for real-time printer updates."""
    ws_response = web.WebSocketResponse()
    await ws_response.prepare(request)

    client_ip = request.remote or "unknown"
    logger.info("WebSocket connected from %s", client_ip)

    # Log connection
    log_cb = request.app.get("log_callback")
    if log_cb:
        log_cb("websocket_connect", {
            "ip": client_ip,
            "user_agent": request.headers.get("User-Agent", ""),
            "timestamp": time.time(),
        })

    # Send connected message
    config = request.app.get("config", {})
    api_key = config.get("ground", {}).get("api_key", "")
    await ws_response.send_json({
        "connected": {
            "version": "1.9.3",
            "display_version": "1.9.3",
            "apikey": api_key,
            "branch": "master",
            "plugin_hash": "a1b2c3d4",
        }
    })

    # Track in app
    ws_clients = request.app.setdefault("ws_clients", set())
    ws_clients.add(ws_response)

    try:
        # Start sending periodic updates
        sim = request.app.get("simulator")
        while not ws_response.closed:
            if sim:
                temps = sim.get_temperatures()
                snapshot = job_snapshot(sim, request.app.get("firmware"))
                state_text = snapshot["state"]
                msg = {
                    "current": {
                        "state": {
                            "text": state_text,
                            "flags": {
                                "operational": True,
                                "printing": state_text == "Printing",
                                "paused": state_text == "Paused",
                                "error": state_text == "Error",
                                "ready": state_text == "Operational",
                                "sdReady": True,
                            },
                        },
                        "job": snapshot["job"],
                        "progress": snapshot["progress"],
                        "temps": [{
                            "time": int(time.time()),
                            "tool0": {
                                "actual": temps["hotend"]["current"],
                                "target": temps["hotend"]["target"],
                            },
                            "bed": {
                                "actual": temps["bed"]["current"],
                                "target": temps["bed"]["target"],
                            },
                        }],
                        "logs": [],
                        "messages": [],
                    }
                }
                try:
                    await ws_response.send_json(msg)
                except Exception:
                    break

            try:
                message = await ws_response.receive(timeout=1)
                if message.type in (web.WSMsgType.CLOSE, web.WSMsgType.CLOSED, web.WSMsgType.ERROR):
                    break
            except TimeoutError:
                pass
    except asyncio.CancelledError:
        pass
    finally:
        ws_clients.discard(ws_response)
        logger.info("WebSocket disconnected from %s", client_ip)

    return ws_response


def create_web_app(simulator, firmware, config: dict,
                   log_callback=None, telemetry=None) -> web.Application:
    """
    Create and configure the OctoPrint web application.

    Args:
        simulator: PrinterSimulator instance
        firmware: MarlinEmulator instance
        config: HoneyPrint configuration dict
        log_callback: Function to call for logging interactions
    """
    app = web.Application()

    # Store shared objects
    app["simulator"] = simulator
    app["firmware"] = firmware
    app["config"] = config
    app["log_callback"] = log_callback
    app["telemetry"] = telemetry

    # Setup authentication
    auth = OctoPrintAuth(config)
    if log_callback:
        auth.set_log_callback(log_callback)
    app["auth"] = auth

    # Setup routes
    setup_api_routes(app)

    # Terminal endpoint (for web UI direct G-code)
    app.router.add_post("/api/terminal", terminal_handler)
    app.router.add_post("/api/stats/collect", ui_interaction_handler)

    # WebSocket
    app.router.add_get("/ws", websocket_handler)
    app.router.add_get("/sockjs/websocket", websocket_handler)
    # analyst routes are intentionally not exposed on the public port

    # Static files
    app.router.add_static("/static", str(STATIC_DIR))

    # Index page (must be last - catch-all)
    app.router.add_get("/", index_handler)

    # CORS middleware
    @web.middleware
    async def cors_middleware(request, handler):
        if request.method == "OPTIONS":
            response = web.Response()
        else:
            response = await handler(request)
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Methods"] = (
            "GET, POST, PUT, DELETE, OPTIONS"
        )
        response.headers["Access-Control-Allow-Headers"] = (
            "Content-Type, X-Api-Key, Authorization"
        )
        # Disable caching for static UI assets so iterative dev/edits show up
        if request.path.startswith("/static/") or request.path == "/":
            response.headers["Cache-Control"] = "no-store, must-revalidate"
        return response

    app.middlewares.append(cors_middleware)

    # Request logging middleware
    @web.middleware
    async def logging_middleware(request, handler):
        start = time.time()
        try:
            response = await handler(request)
        except web.HTTPException as error:
            response = error
        except Exception as error:
            logger.error("Request error: %s %s - %s",
                         request.method, request.path, error)
            response = web.json_response({"error": str(error)}, status=500)
        if log_callback and not request.path.startswith("/static/"):
            log_callback("web_request", {
                "method": request.method,
                "path": request.path,
                "status": response.status,
                "ip": request.remote or "unknown",
                "elapsed_ms": round((time.time() - start) * 1000, 2),
            })
        return response

    app.middlewares.append(logging_middleware)

    logger.info("OctoPrint web application created")
    return app
