"""OctoPrint single-file audit plugin installed into an owned plugins folder.

Hooks enqueue bounded, minimal observations. A worker sends authenticated local
UDP messages; loss and queue drops are surfaced via the admin-only status API.
Raw headers, request bodies, query strings, event payloads and command arguments
are deliberately omitted. Serial responses are counted, not copied.
"""

from datetime import datetime, timezone
from html import escape
import json
from pathlib import Path
import queue
import hashlib
import re
import socket
import threading
from uuid import uuid4

import octoprint.plugin


class HoneyPrintAudit(octoprint.plugin.StartupPlugin,
                     octoprint.plugin.ShutdownPlugin,
                     octoprint.plugin.SettingsPlugin,
                     octoprint.plugin.EventHandlerPlugin,
                     octoprint.plugin.ProgressPlugin,
                     octoprint.plugin.SimpleApiPlugin,
                     octoprint.plugin.BlueprintPlugin,
                     octoprint.plugin.AssetPlugin):
    def __init__(self):
        self._queue = queue.Queue(maxsize=65536)
        self._stop = threading.Event()
        self._worker = None
        self._lock = threading.Lock()
        self._sent = self._dropped = self._errors = self._received = 0
        self._position = None
        self._position_sequence = 0
        self._controls = {'motors': 'on', 'fan_percent': 0,
                          'feed_percent': 100, 'flow_percent': 100}
        self._target = None
        self._token = None
        self._flags = {}

    def get_settings_defaults(self):
        return {'port': None, 'token': None, 'instance_id': None,
                'http': True, 'gcode': True, 'state': True}

    def on_after_startup(self):
        port = self._settings.get_int(['port'])
        token = self._settings.get(['token'])
        if not port or not isinstance(token, str) or len(token) < 32:
            return
        self._target = ('127.0.0.1', port)
        self._token = token
        self._flags = {key: self._settings.get_boolean([key]) for key in ('http', 'gcode', 'state')}
        self._stop.clear()
        self._worker = threading.Thread(target=self._send, name='HoneyPrintAudit', daemon=True)
        self._worker.start()
        try:
            # The API hook sees only /api/...; this one sees page loads and unknown paths
            # (scanners, wordlists) too. Added directly: the app is already serving.
            from octoprint.server import app
            app.after_request_funcs.setdefault(None, []).append(self.after_page_request)
        except Exception:
            pass
        self._emit('plugin', 'audit.started', 'observe', 'started')

    def _emit(self, source, kind, action, outcome, metadata=None):
        if self._target is None or self._stop.is_set():
            return
        event = {'source': source, 'event_type': kind, 'action': action,
                 'outcome': outcome, 'simulation': True,
                 'event_id': str(uuid4()), 'timestamp': datetime.now(timezone.utc).isoformat(),
                 'metadata': metadata or {}}
        try:
            # Wait briefly instead of dropping evidence while G-code streams during a print.
            self._queue.put(event, timeout=1)
        except queue.Full:
            with self._lock:
                self._dropped += 1

    def _send(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as channel:
            channel.settimeout(0.2)
            while not self._stop.is_set() or not self._queue.empty():
                try:
                    event = self._queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                try:
                    payload = json.dumps({'token': self._token, 'event': event}).encode('utf-8')
                    channel.sendto(payload, self._target)
                    with self._lock:
                        self._sent += 1
                except (OSError, ValueError):
                    with self._lock:
                        self._errors += 1
                finally:
                    self._queue.task_done()

    def on_shutdown(self):
        self._stop.set()
        if self._worker:
            self._worker.join(timeout=2)

    def on_event(self, event, payload):
        if self._flags.get('state'):
            self._emit('plugin', 'platform.event', 'state', 'observed', {'event': str(event)[:128]})
            if event in ('FileAdded', 'FileRemoved', 'FileMoved'):
                details = payload if isinstance(payload, dict) else {}
                name = details.get('name') or details.get('path')
                metadata = {'filename': name.rsplit('/', 1)[-1][:120]
                            if isinstance(name, str) else None,
                            'storage': str(details.get('storage', ''))[:40]}
                path = details.get('path')
                if isinstance(path, str) and len(path) <= 480:
                    # Relative path in OctoPrint's storage, so HoneyPrint can retain the file.
                    metadata['path'] = path
                self._emit('plugin', 'file.artifact',
                           {'FileAdded': 'add', 'FileRemoved': 'remove',
                            'FileMoved': 'move'}[event], 'observed', metadata)
            elif event == 'FileSelected':
                details = payload if isinstance(payload, dict) else {}
                name = details.get('name') or details.get('file')
                self._emit('plugin', 'printer.job', 'select', 'observed',
                           {'filename': name.rsplit('/', 1)[-1][:120]
                            if isinstance(name, str) else None})
            actions = {'PrintStarted': 'start', 'PrintPaused': 'pause',
                       'PrintResumed': 'resume', 'PrintCancelled': 'cancel',
                       'PrintFailed': 'failed', 'PrintDone': 'complete'}
            if event in actions:
                details = payload if isinstance(payload, dict) else {}
                filename = details.get('name') or details.get('path')
                metadata = {'filename': filename.rsplit('/', 1)[-1][:120]
                            if isinstance(filename, str) else None}
                progress = details.get('progress')
                if type(progress) in (int, float) and 0 <= progress <= 100:
                    metadata['progress'] = progress
                elif event == 'PrintDone':
                    metadata['progress'] = 100
                for field, label in (('size', 'size_bytes'), ('time', 'elapsed_seconds')):
                    value = details.get(field)
                    if type(value) in (int, float) and 0 <= value < 1e12:
                        metadata[label] = value
                storage = details.get('origin')
                if isinstance(storage, str):
                    metadata['storage'] = storage[:40]
                self._emit('plugin', 'printer.job', actions[event], 'observed', metadata)

    def on_print_progress(self, storage, path, progress):
        if (self._flags.get('state') and isinstance(path, str)
                and type(progress) is int and 0 <= progress <= 100):
            self._emit('plugin', 'printer.job', 'progress', 'observed',
                       {'filename': path.rsplit('/', 1)[-1][:120], 'progress': progress})

    def gcode_sent(self, comm, phase, cmd, cmd_type, gcode, *args, **kwargs):
        if isinstance(cmd, str):
            match = re.match(r'^\s*(M18|M84|M17|M106|M107|M220|M221|G0|G1|G28)\b', cmd, re.I)
            if match:
                code = match.group(1).upper()
                value = re.search(r'\bS(\d+)\b', cmd, re.I)
                with self._lock:
                    if code in ('M18', 'M84'):
                        self._controls['motors'] = 'off'
                    elif code in ('M17', 'G0', 'G1', 'G28'):
                        self._controls['motors'] = 'on'
                    elif code == 'M106':
                        self._controls['fan_percent'] = round(int(value.group(1)) * 100 / 255) if value else 100
                    elif code == 'M107':
                        self._controls['fan_percent'] = 0
                    elif code in ('M220', 'M221') and value:
                        self._controls['feed_percent' if code == 'M220' else 'flow_percent'] = int(value.group(1))
        if self._flags.get('gcode'):
            code = gcode if isinstance(gcode, str) and re.fullmatch(r'[GMT][0-9]+', gcode) else 'other'
            self._emit('firmware', 'printer.command', 'send', 'sent', {'gcode': code})
        # None leaves the serial command unchanged.

    def gcode_received(self, comm, line, *args, **kwargs):
        with self._lock:
            self._received += 1
            if isinstance(line, str):
                match = re.search(r'\bX:([+-]?\d+(?:\.\d+)?)\s+Y:([+-]?\d+(?:\.\d+)?)\s+Z:([+-]?\d+(?:\.\d+)?)\b', line)
                if match:
                    self._position = {axis: float(value) for axis, value in zip(('x', 'y', 'z'), match.groups())}
                    extrusion = re.search(r'\bE:([+-]?\d+(?:\.\d+)?)', line)
                    if extrusion:
                        self._position['e'] = float(extrusion.group(1))
                    self._position_sequence += 1
        return line

    def after_request(self, response):
        from flask import request
        rule = request.url_rule.rule if request.url_rule else 'unmatched'
        if request.endpoint == 'plugin.honeyprint_audit.record_browser_interaction':
            return response
        interactive = (request.method != 'GET' or response.status_code >= 400
                       or rule == 'frontend')
        if self._flags.get('http') and interactive and rule != '/api/plugin/<string:name>':
            self._emit('api', 'http.request', request.method, 'observed',
                       self._with_agent({'route': rule[:256], 'status': response.status_code}, request))
            if request.method == 'POST' and rule == '/api/login':
                try:
                    supplied = request.get_json(silent=True)
                except RecursionError:
                    supplied = None
                if not isinstance(supplied, dict):
                    supplied = request.form
                if 'user' in supplied and 'pass' in supplied:
                    self._emit('api', 'auth.login', 'login',
                               'accepted' if response.status_code == 200 else 'rejected',
                               {'status': response.status_code})
            if request.method == 'POST' and rule == '/api/logout' and response.status_code == 200:
                self._emit('api', 'auth.logout', 'logout', 'accepted', {'status': response.status_code})
            upload_route = rule.startswith('/api/files/') and '/' not in rule[len('/api/files/'):]
            if request.method == 'POST' and response.status_code >= 400 and upload_route:
                reason = {400: 'Invalid upload', 403: 'Upload permission refused',
                          409: 'File is busy or overwrite was refused', 413: 'Upload exceeds the size limit',
                          415: 'Unsupported file type'}.get(response.status_code, 'Upload request failed')
                self._emit('api', 'file.artifact', 'upload', 'rejected',
                           {'route': rule, 'status': response.status_code, 'reason': reason})
        return response

    PAGES = ('/', '/login', '/login/', '/recovery', '/recovery/')

    def after_page_request(self, response):
        """Record web page loads, non-GET requests and failed requests outside /api/."""
        try:
            from flask import request
            path = request.path or '/'
            if not self._flags.get('http') or path.startswith('/api/'):
                return response
            if request.endpoint == 'plugin.honeyprint_audit.record_browser_interaction':
                return response
            status = response.status_code
            if request.method in ('GET', 'HEAD') and status < 400 and path not in self.PAGES:
                return response          # page assets (scripts, styles, plugin files)
            if request.url_rule is not None and status != 404:
                metadata = {'route': request.url_rule.rule[:256], 'status': status}
            else:
                # Unknown paths are kept as a short fingerprint, never the path itself.
                metadata = {'route': 'other', 'status': status,
                            'route_fingerprint': hashlib.sha256(path.encode('utf-8', 'replace')).hexdigest()[:12]}
            self._emit('web', 'http.request', request.method[:16], 'observed', self._with_agent(metadata, request))
            if (request.method == 'GET' and path in self.PAGES and status == 200
                    and response.mimetype == 'text/html' and not response.direct_passthrough):
                from flask import url_for
                asset = url_for('plugin.honeyprint_audit.static', filename='js/ui_capture.js')
                endpoint = url_for('plugin.honeyprint_audit.record_browser_interaction')
                script = (f'<script defer src="{escape(asset, quote=True)}" '
                          f'data-honeyprint-endpoint="{escape(endpoint, quote=True)}"></script>')
                response.set_data(response.get_data(as_text=True).replace('</head>', script + '</head>', 1))
        except Exception:
            pass
        return response

    @staticmethod
    def _with_agent(metadata, request):
        # The client's self-declared name: a browser or a scanner tool (nmap, nikto, gobuster, ...).
        agent = request.headers.get('User-Agent')
        if isinstance(agent, str) and agent:
            metadata['user_agent'] = re.sub(r'[^\x20-\x7e]', '?', agent)[:160]
        # The dedicated EC2 proxy replaces this header with the peer address.
        # Treat the value as an observation, never as an authentication input.
        forwarded = request.headers.get('X-HoneyPrint-Client-IP')
        if forwarded and request.remote_addr in ('127.0.0.1', '::1'):
            try:
                from ipaddress import ip_address
                metadata['client_ip'] = str(ip_address(forwarded))
            except ValueError:
                pass
        return metadata

    def gcode_queued(self, comm, phase, cmd, cmd_type, gcode, subcode=None, tags=None, *args, **kwargs):
        """Record G-code sent through the API (terminal, control buttons, temperature targets).

        Lines streamed from a print file and OctoPrint's own polling are left out. Only the
        code and its numeric values are kept (e.g. M104 S200), never free text.
        """
        try:
            tags = tags or set()
            if self._flags.get('gcode') and 'source:api' in tags and isinstance(cmd, str):
                words = cmd.split(';', 1)[0].split()
                code = (gcode or (words[0] if words else '')).upper()
                if re.fullmatch(r'[GMT]\d{1,5}', code or ''):
                    metadata = {'gcode': code}
                    for word in words[1:]:
                        match = re.fullmatch(r'([XYZEFSP])([+-]?\d+(?:\.\d*)?|[+-]?\.\d+)', word, re.I)
                        if match:
                            metadata['parameter_' + match.group(1).lower()] = float(match.group(2))
                    self._emit('api', 'printer.command', 'submit', 'observed', metadata)
        except Exception:
            pass
        return None

    def request_hooks(self, *args, **kwargs):
        return [self.after_request]

    def is_api_protected(self):
        return True

    def is_api_adminonly(self):
        return False

    def get_blueprint(self):
        cached = getattr(self, '_blueprint', None)
        if cached is not None:
            return cached
        blueprint = super().get_blueprint()
        blueprint.add_url_rule('/interactions', view_func=self.record_browser_interaction, methods=['POST'])
        return blueprint

    def is_blueprint_protected(self):
        # This endpoint records the login form before a browser has a session.
        return False

    def record_browser_interaction(self):
        from flask import request
        origin = request.headers.get('Origin')
        if (request.mimetype != 'application/json' or not 1 <= (request.content_length or 0) <= 4096
                or (origin and origin not in {f'http://{request.host}', f'https://{request.host}'})):
            return '', 400
        try:
            data = request.get_json(silent=True)
        except RecursionError:
            return '', 400
        page = data.get('page') if isinstance(data, dict) else None
        if not isinstance(page, str):
            return '', 400
        if not page.rstrip('/').endswith('/login'):
            from octoprint.access.permissions import Permissions
            if not Permissions.STATUS.can():
                return '', 403
        return ('', 204) if self._record_ui(data) else ('', 400)

    def get_assets(self):
        return {'js': ['js/controls.js']}

    def get_asset_folder(self):
        return str(Path(__file__).parent / 'static')

    def on_api_get(self, request):
        from flask import jsonify
        with self._lock:
            return jsonify(instance_id=self._settings.get(['instance_id']),
                           active=bool(self._worker and self._worker.is_alive()),
                           sent=self._sent, dropped=self._dropped, errors=self._errors,
                           serial_received=self._received, queued=self._queue.qsize(),
                           position=self._position, position_sequence=self._position_sequence,
                           controls=dict(self._controls))

    def get_api_commands(self):
        return {'ui_interaction': ['action', 'control', 'page']}

    # Same rules as telemetry/ui_capture.py (this plugin runs inside OctoPrint and cannot import it).
    UI_ACTIONS = frozenset(('click', 'double_click', 'context_menu', 'change', 'input', 'submit',
                            'file_select', 'file_drop', 'page_view', 'navigate', 'page_leave'))

    @staticmethod
    def _ui_text(value, limit):
        return (isinstance(value, str) and 1 <= len(value) <= limit
                and not any(ord(c) < 32 or 0xd800 <= ord(c) <= 0xdfff for c in value))

    def on_api_command(self, command, data):
        if command != 'ui_interaction' or not isinstance(data, dict):
            return
        # OctoPrint adds the command name itself to the data.
        self._record_ui({key: value for key, value in data.items() if key != 'command'})

    def _record_ui(self, data):
        if not set(data) <= {'action', 'control', 'page', 'element', 'from', 'filename', 'size_bytes'}:
            return False
        action, control, page = (data.get(key) for key in ('action', 'control', 'page'))
        if (not isinstance(action, str) or action not in self.UI_ACTIONS or not self._ui_text(control, 120)
                or not self._ui_text(page, 160) or not page.startswith('/')):
            return False
        metadata = {'control': control, 'page': page}
        if 'element' in data:
            if not self._ui_text(data['element'], 40):
                return False
            metadata['element'] = data['element']
        if 'from' in data:
            if action != 'navigate' or not self._ui_text(data['from'], 160) or not data['from'].startswith('/'):
                return False
            metadata['from'] = data['from']
        if action in ('file_select', 'file_drop'):
            filename, size = data.get('filename'), data.get('size_bytes')
            if (not self._ui_text(filename, 240) or any(char in filename for char in '/\\\x7f')
                    or type(size) is not int or size < 0):
                return False
            metadata.update(filename=filename, size_bytes=size)
        elif set(data) & {'filename', 'size_bytes'}:
            return False
        if self._flags.get('http'):
            self._emit('webui', 'ui.interaction', action, 'observed', metadata)
        return True


__plugin_name__ = 'HoneyPrint Audit'
__plugin_pythoncompat__ = '>=3.10,<3.14'


def __plugin_load__():
    global __plugin_implementation__, __plugin_hooks__
    __plugin_implementation__ = HoneyPrintAudit()
    __plugin_hooks__ = {
        'octoprint.comm.protocol.gcode.sent': __plugin_implementation__.gcode_sent,
        'octoprint.comm.protocol.gcode.queuing': __plugin_implementation__.gcode_queued,
        'octoprint.comm.protocol.gcode.received': __plugin_implementation__.gcode_received,
        'octoprint.server.api.after_request': __plugin_implementation__.request_hooks,
    }
