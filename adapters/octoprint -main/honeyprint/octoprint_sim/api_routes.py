"""
OctoPrint REST API Simulation.

Implements the OctoPrint REST API endpoints that adversaries are most
likely to interact with. This is analogous to HoneySat's Ground Software
command interface.

Key API groups:
- /api/version: Version information
- /api/connection: Printer connection state
- /api/printer: Printer state and commands
- /api/job: Print job management
- /api/files: File upload and management
- /api/settings: Printer settings
- /api/system: System commands
- /api/login: Authentication
"""

import time
import json
import logging
import re
from hashlib import sha256
from pathlib import Path
from urllib.parse import quote
from aiohttp import web

logger = logging.getLogger("honeyprint.api")

ALLOWED_UPLOAD_EXTENSIONS = {".gcode", ".gco", ".g", ".nc", ".bgcode"}
MAX_UPLOAD_BYTES = 32 * 1024 * 1024


def _allowed_upload_extensions_text() -> str:
    return ", ".join(sorted(ALLOWED_UPLOAD_EXTENSIONS))


def _is_allowed_upload_filename(filename: str) -> bool:
    return (bool(filename) and filename == filename.strip() and not filename.startswith('.')
            and not re.search(r'[/\\"\x00-\x1f\x7f\ud800-\udfff]', filename)
            and len(filename.encode('utf-8')) <= 240
            and Path(filename).suffix.lower() in ALLOWED_UPLOAD_EXTENSIONS)


def setup_api_routes(app: web.Application) -> None:
    """Register all OctoPrint API routes."""
    # Public endpoints
    app.router.add_get("/api/version", api_version)
    app.router.add_post("/api/login", login)
    app.router.add_get("/api/login", login_get)
    app.router.add_post("/api/logout", logout)

    # Authenticated endpoints
    app.router.add_get("/api/connection", api_connection)
    app.router.add_post("/api/connection", api_connection_command)
    app.router.add_get("/api/printer", api_printer_state)
    app.router.add_post("/api/printer/command", api_printer_command)
    app.router.add_get("/api/printer/tool", api_printer_tool)
    app.router.add_post("/api/printer/tool", api_printer_tool_cmd)
    app.router.add_get("/api/printer/bed", api_printer_bed)
    app.router.add_post("/api/printer/bed", api_printer_bed_cmd)
    app.router.add_get("/api/printer/sd", api_printer_sd)
    app.router.add_post("/api/printer/sd", api_printer_sd_cmd)
    app.router.add_get("/api/job", api_job)
    app.router.add_post("/api/job", api_job_command)
    app.router.add_get("/api/files", api_files_list)
    app.router.add_get("/api/files/{location}", api_files_list_location)
    app.router.add_post("/api/files/{location}", api_files_upload)
    app.router.add_get("/api/files/{location}/{filename}", api_file_info)
    app.router.add_post("/api/files/{location}/{filename}", api_file_command)
    app.router.add_delete("/api/files/{location}/{filename}", api_file_delete)
    app.router.add_get("/downloads/files/{location}/{filename}", api_file_download)
    app.router.add_get("/api/settings", api_settings)
    app.router.add_post("/api/settings", api_settings_save)
    app.router.add_get("/api/system/commands", api_system_commands)
    app.router.add_post("/api/system/commands/{source}/{action}",
                        api_system_command_exec)
    app.router.add_get("/api/printerprofiles", api_printer_profiles)
    app.router.add_get("/api/slicing", api_slicing)
    app.router.add_get("/plugin/tracking/track", api_tracking)


def _check_auth(request: web.Request) -> bool:
    auth = request.app.get("auth")
    if auth:
        return auth.check_request(request)
    return True


def _log_interaction(request: web.Request, action: str, data: dict = None):
    log_cb = request.app.get("log_callback")
    if log_cb:
        log_cb("api_interaction", {
            "action": action,
            "method": request.method,
            "path": str(request.path),
            "ip": request.remote or "unknown",
            "user_agent": request.headers.get("User-Agent", ""),
            "data": data,
            "timestamp": time.time(),
        })


# === Public Endpoints ===

async def api_version(request: web.Request) -> web.Response:
    _log_interaction(request, "version_check")
    return web.json_response({
        "api": "0.1",
        "server": "1.9.3",
        "text": "OctoPrint 1.9.3",
    })


async def login(request: web.Request) -> web.Response:
    auth = request.app.get("auth")
    if auth:
        return await auth.login_handler(request)
    return web.json_response({"error": "Auth not configured"}, status=500)


async def logout(request: web.Request) -> web.Response:
    return await request.app['auth'].logout_handler(request)


async def login_get(request: web.Request) -> web.Response:
    if _check_auth(request):
        return web.json_response({
            "name": "admin",
            "active": True,
            "user": True,
            "admin": True,
        })
    return web.json_response({}, status=200)


# === Connection ===

async def api_connection(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    _log_interaction(request, "connection_status")
    cfg = request.app.get("config", {})
    printer = cfg.get("printer", {})
    return web.json_response({
        "current": {
            "state": "Operational",
            "port": printer.get("serial_port", "/dev/ttyUSB0"),
            "baudrate": printer.get("baud_rate", 115200),
            "printerProfile": "_default",
        },
        "options": {
            "ports": [printer.get("serial_port", "/dev/ttyUSB0")],
            "baudrates": [115200, 250000],
            "printerProfiles": [
                {"id": "_default", "name": printer.get("name", "Default")}
            ],
            "portPreference": printer.get("serial_port", "/dev/ttyUSB0"),
            "baudratePreference": printer.get("baud_rate", 115200),
            "autoconnect": True,
        },
    })


async def api_connection_command(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    data = await request.json()
    _log_interaction(request, "connection_command", data)
    return web.Response(status=204)


# === Printer State ===

async def api_printer_state(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    _log_interaction(request, "printer_state")
    sim = request.app.get("simulator")
    if not sim:
        return web.json_response({"error": "Not connected"}, status=409)

    temps = sim.get_temperatures()
    job = sim.print_job.get_status()

    state_text = "Operational"
    state_flags = {
        "operational": True,
        "paused": False,
        "printing": False,
        "pausing": False,
        "cancelling": False,
        "sdReady": True,
        "error": False,
        "ready": True,
        "closedOrError": False,
    }
    if job["state"] == "printing":
        state_text = "Printing"
        state_flags["printing"] = True
        state_flags["ready"] = False
    elif job["state"] == "paused":
        state_text = "Paused"
        state_flags["paused"] = True

    return web.json_response({
        "temperature": {
            "tool0": {
                "actual": temps["hotend"]["current"],
                "target": temps["hotend"]["target"],
                "offset": 0,
            },
            "bed": {
                "actual": temps["bed"]["current"],
                "target": temps["bed"]["target"],
                "offset": 0,
            },
        },
        "sd": {"ready": True},
        "position": sim.get_position(),
        "state": {
            "text": state_text,
            "flags": state_flags,
        },
    })


async def api_printer_command(request: web.Request) -> web.Response:
    """Send G-code commands to the printer."""
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    data = await request.json()
    commands = data.get("commands", [])
    _log_interaction(request, "gcode_command", {"commands": commands})

    firmware = request.app.get("firmware")
    if firmware:
        for cmd in commands:
            telemetry = request.app.get("telemetry")
            if telemetry:
                telemetry.record("api_command", {
                    "command": cmd,
                    "source": "octoprint_api",
                    "ip": request.remote or "unknown",
                })
            await firmware.process_command(cmd)

    return web.Response(status=204)


async def api_printer_tool(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    sim = request.app.get("simulator")
    temps = sim.get_temperatures() if sim else {}
    return web.json_response({
        "tool0": {
            "actual": temps.get("hotend", {}).get("current", 22.0),
            "target": temps.get("hotend", {}).get("target", 0.0),
            "offset": 0,
        },
    })


async def api_printer_tool_cmd(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    data = await request.json()
    _log_interaction(request, "tool_command", data)
    command = data.get("command", "")
    sim = request.app.get("simulator")
    if sim and command == "target":
        targets = data.get("targets", {})
        if "tool0" in targets:
            sim.set_hotend_temp(targets["tool0"])
    elif sim and command == "extrude":
        amount = data.get("amount", 0)
        sim.move(e=amount)
    return web.Response(status=204)


async def api_printer_bed(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    sim = request.app.get("simulator")
    temps = sim.get_temperatures() if sim else {}
    return web.json_response({
        "bed": {
            "actual": temps.get("bed", {}).get("current", 22.0),
            "target": temps.get("bed", {}).get("target", 0.0),
            "offset": 0,
        },
    })


async def api_printer_bed_cmd(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    data = await request.json()
    _log_interaction(request, "bed_command", data)
    sim = request.app.get("simulator")
    if sim and data.get("command") == "target":
        sim.set_bed_temp(data.get("target", 0))
    return web.Response(status=204)


async def api_printer_sd(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    return web.json_response({"ready": True})


async def api_printer_sd_cmd(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    data = await request.json()
    _log_interaction(request, "sd_command", data)
    return web.Response(status=204)


# === Job ===

def job_snapshot(sim, firmware):
    status = sim.print_job.get_status() if sim else {}
    selected = firmware.sd.get_selected_file() if firmware else None
    state = status.get("state", "idle")
    show_run = state not in {"idle"} and (
        state in {"printing", "paused", "cancelling", "error"}
        or not selected or selected.name == status.get("filename")
    )
    filename = status.get("filename") if show_run else (selected.name if selected else None)
    stored = firmware.sd.get_file(filename) if firmware and filename else None
    return {
        "job": {
            "file": {
                "name": filename,
                "display": filename,
                "path": filename,
                "type": "machinecode",
                "typePath": ["machinecode", "gcode"],
                "origin": "local" if filename else None,
                "size": stored.size if stored else status.get("file_size") if show_run else None,
                "date": int(stored.upload_time) if stored else None,
            },
            "estimatedPrintTime": status.get("estimated_total") if show_run else None,
            "filament": {"tool0": {"length": status.get("filament_used_mm", 0) if show_run else 0, "volume": 0}},
        },
        "progress": {
            "completion": status.get("progress") if show_run else None,
            "filepos": None,
            "printTime": int(status["elapsed_time"]) if show_run else None,
            "printTimeLeft": int(status["estimated_remaining"]) if show_run else None,
            "printTimeLeftOrigin": "estimate" if show_run else None,
            "currentLine": status.get("current_line", 0) if show_run else 0,
            "totalLines": status.get("total_lines", 0) if show_run else 0,
            "currentCommand": status.get("current_command", "") if show_run else "",
            "currentLayer": status.get("current_layer", 0) if show_run else 0,
            "totalLayers": status.get("total_layers", 0) if show_run else 0,
        },
        "state": _map_job_state(state),
    }


async def api_job(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    _log_interaction(request, "job_status")
    return web.json_response(job_snapshot(request.app.get("simulator"), request.app.get("firmware")))


def start_selected(sim, selected):
    if selected is None:
        return web.json_response({"error": "Select a G-code file before starting"}, status=409)
    if sim.print_job.current_job.state.value in {"printing", "paused"}:
        return web.json_response({"error": "Finish or cancel the current print first"}, status=409)
    if selected.name.lower().endswith(".bgcode") or b"\0" in selected.payload():
        return web.json_response({"error": "Only text G-code files can be printed. This file is available for download."},
                                 status=422)
    if not sim.start_print_file(selected.name, selected.content):
        return web.json_response({"error": "The selected file contains no printable G-code"}, status=422)
    return None


async def api_job_command(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    data = await request.json()
    command = data.get("command", "")
    _log_interaction(request, "job_command", {"command": command})
    sim = request.app["simulator"]
    if command == "start":
        firmware = request.app.get("firmware")
        error = start_selected(sim, firmware.sd.get_selected_file() if firmware else None)
        if error is not None:
            return error
    elif command == "cancel":
        if not sim.cancel_print():
            return web.json_response({"error": "There is no active print to cancel"}, status=409)
        sim.set_hotend_temp(0)
        sim.set_bed_temp(0)
        sim.set_fan_speed(0)
    elif command == "pause" or command == "resume":
        action = data.get("action", "toggle" if command == "pause" else "resume")
        if action == "toggle":
            action = "resume" if sim.print_job.current_job.state.value == "paused" else "pause"
        if action not in ("pause", "resume"):
            return web.json_response({"error": "Unknown pause action"}, status=400)
        changed = sim.resume_print() if action == "resume" else sim.pause_print()
        if not changed:
            return web.json_response({"error": f"Cannot {action} the current print"}, status=409)
    else:
        return web.json_response({"error": "Unknown job command"}, status=400)
    return web.Response(status=204)


# === Files ===

async def api_files_list(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    _log_interaction(request, "files_list")
    firmware = request.app.get("firmware")
    files = firmware.sd.list_files() if firmware else []
    return web.json_response({
        "files": [_format_file_entry(f, "local") for f in files],
        "free": "4.2GB",
        "total": "7.4GB",
    })


async def api_files_list_location(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    location = request.match_info["location"]
    _log_interaction(request, "files_list_location", {"location": location})
    firmware = request.app.get("firmware")
    files = firmware.sd.list_files() if firmware else []
    return web.json_response({
        "files": [_format_file_entry(f, location) for f in files],
        "free": "4.2GB",
        "total": "7.4GB",
    })


async def api_files_upload(request: web.Request) -> web.Response:
    """Retain the exact uploaded bytes and report the actual stored file."""
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)

    location = request.match_info["location"]
    filename = ""
    content = bytearray()
    select = False
    print_after = False

    def reject(status, message):
        details = {"size": len(content), "status": status, "reason": message,
                   "ip": request.remote or "unknown"}
        if _is_allowed_upload_filename(filename):
            details["filename"] = filename
        callback = request.app.get("log_callback")
        if callback:
            callback("file_upload_rejected", details)
        return web.json_response({"error": message}, status=status)

    try:
        reader = await request.multipart()
        async for part in reader:
            if part.name == "file":
                if filename:
                    return reject(400, "Upload one file at a time")
                filename = part.filename or ""
                if not _is_allowed_upload_filename(filename):
                    return reject(400, f"Use a valid filename ending in {_allowed_upload_extensions_text()}")
                while chunk := await part.read_chunk():
                    if len(content) + len(chunk) > MAX_UPLOAD_BYTES:
                        return reject(413, "The file exceeds the 32 MiB upload limit")
                    content.extend(chunk)
            elif part.name in {"select", "print"}:
                raw = await part.read_chunk()
                enabled = raw.strip().lower() == b"true"
                if part.name == "select":
                    select = enabled
                else:
                    print_after = enabled
    except (ValueError, AssertionError):
        return reject(400, "Invalid file upload request")

    if not filename or not content:
        return reject(400, "Select a nonempty G-code file")

    firmware = request.app.get("firmware")
    sim = request.app.get("simulator")
    if not firmware or not sim:
        return reject(503, "File storage is unavailable")
    active = sim.print_job.current_job
    if active.state.value in {"printing", "paused"} and (
        active.filename.upper() == filename.upper() or select or print_after
    ):
        return reject(409, "Finish or cancel the current print before replacing or selecting its file")

    try:
        uploaded = firmware.sd.upload_file(filename, bytes(content), preserve_name=location == "local")
    except OSError:
        logger.exception("Could not persist an uploaded file")
        return reject(507, "Could not save the file to printer storage")

    telemetry = request.app.get("telemetry")
    if telemetry:
        telemetry.record_upload({
            "filename": uploaded.name,
            "original_filename": filename,
            "size": uploaded.size,
            "content_hash": sha256(uploaded.payload()).hexdigest(),
            "ip": request.remote or "unknown",
        })
    if select or print_after:
        firmware.sd.select_file(uploaded.name)
    error = start_selected(sim, uploaded) if print_after else None
    entry = _format_file_entry({"name": uploaded.name, "size": uploaded.size,
                                "date": int(uploaded.upload_time)}, location)
    return web.json_response({
        "files": {location: entry},
        "done": True,
        "effectiveSelect": select or print_after,
        "effectivePrint": print_after and error is None,
    }, status=201)


async def api_file_info(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    filename = request.match_info["filename"]
    _log_interaction(request, "file_info", {"filename": filename})
    firmware = request.app.get("firmware")
    if firmware:
        entry = firmware.sd.get_file(filename)
        if entry is not None:
            return web.json_response(_format_file_entry(
                {"name": entry.name, "size": entry.size, "date": int(entry.upload_time)},
                request.match_info["location"]
            ))
    return web.json_response({"error": "Not found"}, status=404)


async def api_file_command(request: web.Request) -> web.Response:
    """OctoPrint file action: select / select+print / slice."""
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    filename = request.match_info["filename"]
    try:
        data = await request.json()
    except Exception:
        data = {}
    command = data.get("command", "")
    print_after = bool(data.get("print", False))
    _log_interaction(request, "file_command", {
        "filename": filename,
        "command": command,
        "print": print_after,
    })

    firmware = request.app.get("firmware")
    sim = request.app.get("simulator")
    if not firmware or not sim:
        return web.Response(status=204)

    selected = firmware.sd.get_file(filename)
    if selected is None:
        return web.json_response({"error": "Not found"}, status=404)

    if command == "select":
        if sim.print_job.current_job.state.value in {"printing", "paused"}:
            return web.json_response({"error": "Finish or cancel the current print before selecting a file"}, status=409)
        if print_after:
            error = start_selected(sim, selected)
            if error is not None:
                return error
        firmware.sd.select_file(selected.name)
    return web.Response(status=204)


async def api_file_download(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    filename = request.match_info["filename"]
    _log_interaction(request, "file_download", {"filename": filename})
    firmware = request.app.get("firmware")
    if firmware:
        entry = firmware.sd.get_file(filename)
        if entry is not None:
            content_type = "application/octet-stream" if entry.name.lower().endswith(".bgcode") else "text/plain"
            return web.Response(body=entry.payload(), content_type=content_type)
    return web.Response(status=404, text="Not found")


async def api_file_delete(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    filename = request.match_info["filename"]
    _log_interaction(request, "file_delete", {"filename": filename})
    firmware = request.app.get("firmware")
    if firmware:
        sim = request.app.get("simulator")
        active = sim.print_job.current_job if sim else None
        entry = firmware.sd.get_file(filename)
        if active and entry and active.state.value in {"printing", "paused"} and active.filename == entry.name:
            return web.json_response({"error": "Finish or cancel the current print before deleting its file"}, status=409)
        firmware.sd.delete_file(filename)
    return web.Response(status=204)


# === Settings ===

async def api_settings(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    _log_interaction(request, "settings_read")
    cfg = request.app.get("config", {})
    ground = cfg.get("ground", {})
    printer = cfg.get("printer", {})
    return web.json_response({
        "api": {"key": ground.get("api_key", ""), "allowCrossOrigin": True},
        "appearance": {
            "name": printer.get("name", "OctoPrint"),
            "color": "default",
            "colorTransparent": False,
            "defaultLanguage": "_default",
        },
        "feature": {
            "gcodeViewer": True,
            "temperatureGraph": True,
            "sdSupport": True,
            "keyboardControl": True,
        },
        "printer": {
            "defaultExtrusionLength": 5,
            "defaultExtrusionSpeed": 300,
        },
        "serial": {
            "port": printer.get("serial_port", "/dev/ttyUSB0"),
            "baudrate": printer.get("baud_rate", 115200),
            "autoconnect": True,
        },
        "server": {
            "commands": {
                "systemShutdownCommand": "sudo shutdown -h now",
                "systemRestartCommand": "sudo shutdown -r now",
                "serverRestartCommand": "sudo systemctl restart octoprint",
            },
        },
        "webcam": {
            "webcamEnabled": ground.get("enable_webcam", True),
            "streamUrl": ground.get("webcam_url", "/webcam/?action=stream"),
            "snapshotUrl": "/webcam/?action=snapshot",
            "flipH": False,
            "flipV": False,
            "rotate90": False,
        },
        "temperature": {
            "profiles": [
                {"name": "PLA", "extruder": 210, "bed": 60},
                {"name": "ABS", "extruder": 240, "bed": 100},
                {"name": "PETG", "extruder": 230, "bed": 70},
            ],
        },
    })


async def api_settings_save(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    data = await request.json()
    _log_interaction(request, "settings_write", data)
    return web.json_response({})


# === System ===

async def api_system_commands(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    _log_interaction(request, "system_commands_list")
    return web.json_response({
        "core": [
            {
                "action": "shutdown",
                "name": "Shutdown",
                "source": "core",
                "resource": "/api/system/commands/core/shutdown",
                "confirm": "Shut down the system?",
            },
            {
                "action": "reboot",
                "name": "Reboot",
                "source": "core",
                "resource": "/api/system/commands/core/reboot",
                "confirm": "Reboot the system?",
            },
            {
                "action": "restart",
                "name": "Restart OctoPrint",
                "source": "core",
                "resource": "/api/system/commands/core/restart",
                "confirm": "Restart OctoPrint?",
            },
        ],
    })


async def api_system_command_exec(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    source = request.match_info["source"]
    action = request.match_info["action"]
    _log_interaction(request, "system_command_exec", {
        "source": source,
        "action": action,
    })
    logger.warning(
        "System command attempted: %s/%s from %s",
        source, action, request.remote
    )
    return web.Response(status=204)


# === Printer Profiles ===

async def api_printer_profiles(request: web.Request) -> web.Response:
    if not _check_auth(request):
        return web.json_response({"error": "Unauthorized"}, status=403)
    cfg = request.app.get("config", {})
    printer = cfg.get("printer", {})
    vol = printer.get("build_volume", {"x": 220, "y": 220, "z": 250})
    return web.json_response({
        "profiles": {
            "_default": {
                "id": "_default",
                "name": printer.get("name", "Default"),
                "model": printer.get("name", "Default"),
                "color": "default",
                "current": True,
                "default": True,
                "resource": "/api/printerprofiles/_default",
                "volume": {
                    "width": vol.get("x", 220),
                    "depth": vol.get("y", 220),
                    "height": vol.get("z", 250),
                    "formFactor": "rectangular",
                    "origin": "lowerleft",
                },
                "heatedBed": printer.get("heated_bed", True),
                "heatedChamber": printer.get("heated_chamber", False),
                "extruder": {
                    "count": printer.get("num_extruders", 1),
                    "nozzleDiameter": printer.get("nozzle_diameter", 0.4),
                },
                "axes": {
                    "x": {"speed": 6000, "inverted": False},
                    "y": {"speed": 6000, "inverted": False},
                    "z": {"speed": 200, "inverted": False},
                    "e": {"speed": 300, "inverted": False},
                },
            },
        },
    })


async def api_slicing(request: web.Request) -> web.Response:
    return web.json_response({})


async def api_tracking(request: web.Request) -> web.Response:
    return web.Response(status=204)


# === Helpers ===

def _format_file_entry(f: dict, origin: str) -> dict:
    encoded_name = quote(f.get("name", ""), safe='')
    return {
        "name": f.get("name", ""),
        "display": f.get("display", f.get("name", "")),
        "path": f.get("name", ""),
        "type": "machinecode",
        "typePath": ["machinecode", "gcode"],
        "origin": origin,
        "size": f.get("size", 0),
        "date": f.get("date"),
        "refs": {
            "resource": f"/api/files/{origin}/{encoded_name}",
            "download": f"/downloads/files/{origin}/{encoded_name}",
        },
    }


def _map_job_state(state: str) -> str:
    return {
        "idle": "Operational",
        "printing": "Printing",
        "paused": "Paused",
        "cancelling": "Cancelling",
        "completed": "Operational",
        "error": "Error",
    }.get(state, "Operational")
