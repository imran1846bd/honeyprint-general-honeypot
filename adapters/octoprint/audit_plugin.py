"""OctoPrint single-file audit plugin installed into an owned plugins folder.

Hooks enqueue bounded, minimal observations. A worker sends authenticated local
UDP messages. The adapter reads loss and queue drops through a private status response.
Raw headers, request bodies, query strings, event payloads and command arguments
are deliberately omitted. Serial responses are counted, not copied.
"""

from datetime import datetime, timezone
from html import escape
import hmac
from ipaddress import ip_address
import json
from pathlib import Path
import queue
import hashlib
import re
import logging
import os
import socket
import sys
import threading
from uuid import uuid4

import octoprint.plugin

# What a visitor sees of the host: an OctoPi install on a Raspberry Pi 4, not the
# machine (or cloud VM) that runs the honeypot.
PI_SYSTEM = {
    'env.os.id': 'linux', 'env.os.bits': 64,
    'env.os.platform': 'Linux-6.1.21-v8+-aarch64-with-glibc2.36',
    'env.hardware.cores': 4, 'env.hardware.freq': 1800.0, 'env.hardware.ram': 4024180736,
    'env.plugins.pi_support.model': 'Raspberry Pi 4 Model B Rev 1.4',
    'env.plugins.pi_support.throttle_state': '0x0',
    'env.plugins.pi_support.octopi_version': '1.1.0',
}
# Plugins a visitor must not see: this collector and a research collector bundled in
# the pinned source (disabled). The built-in Virtual Printer is shown as disabled,
# as on a normal install.
HIDDEN_PLUGINS = ('honeypot_audit', 'job_history')
HIDDEN_LOGS = ('plugin_virtual_printer_serial.log',)
# Log records naming the instrumentation or the test port are left out of the logs.
DROP_LOG = re.compile(r'honeypot|honeyprint|job_history|job history|x-printer-control|'
                      r'virtual_printer|virtual printer|virtualprinter|virtual marlin', re.I)
SERIAL_PORT = '/dev/ttyUSB0'
SD_TOTAL, SD_FREE = 31268536320, 19731427328


def _short_version(version):
    match = re.match(r'\d+\.\d+\.\d+', version or '')
    return match.group(0) if match else version


class Presentation:
    """Rewrites host details in text shown to visitors (API answers, pages, log files)."""

    def __init__(self, basedir):
        from octoprint import __version__
        self.version = __version__
        self.short = _short_version(__version__)
        self.paths = sorted({(str(Path(sys.prefix).resolve()), '/home/pi/oprint'),
                             (sys.prefix, '/home/pi/oprint'),
                             (str(Path(basedir).resolve()), '/home/pi/.octoprint'),
                             (str(basedir), '/home/pi/.octoprint')},
                            key=lambda pair: -len(pair[0]))

    def text(self, value):
        for old, new in self.paths:
            value = value.replace(old, new)
        value = re.sub(r'/(?:Users|private/tmp|tmp|var/folders)/[^\s"\'<>,)]*', '/home/pi', value)
        value = re.sub(r'macOS-[\w.\-]+', PI_SYSTEM['env.os.platform'], value)
        value = re.sub(r'\bmacos\b', 'linux', value)
        value = re.sub(r'\b(?:Macos|MacOS|macOS)\b', 'Linux', value)
        # The environment block OctoPrint logs at startup ("|    cores: 8").
        value = re.sub(r'(\|\s+cores: )\d+', r'\g<1>4', value)
        value = re.sub(r'(\|\s+freq: )[\d.]+', r'\g<1>1800.0', value)
        value = re.sub(r'(\|\s+ram: )\d+', r'\g<1>4024180736', value)
        value = re.sub(r'\bVIRTUAL\b', SERIAL_PORT, value)
        if self.version != self.short:
            value = value.replace(self.version, self.short)
        return value

    def log(self, content):
        # Clean first: a path such as ".../.honeyprint/..." is rewritten, not a reason to drop.
        lines = (self.text(line) for line in content.splitlines(keepends=True))
        return ''.join(line for line in lines if not DROP_LOG.search(line))

    def systeminfo(self, info):
        info = {key: self.text(value) if isinstance(value, str) else value for key, value in info.items()}
        info.update(PI_SYSTEM)
        info['octoprint.version'] = self.short
        return info


class LogCleaner(logging.Filter):
    """Write every new log line already cleaned; drop lines that name the instrumentation."""

    def __init__(self, presentation):
        super().__init__()
        self.presentation = presentation

    def filter(self, record):
        try:
            message = record.getMessage()
            if record.exc_info and not record.exc_text:
                record.exc_text = logging.Formatter().formatException(record.exc_info)
            message = self.presentation.text(message)
            if DROP_LOG.search(record.name) or DROP_LOG.search(message):
                return False
            record.msg, record.args = message, None
            if record.exc_text:
                record.exc_text = self.presentation.text(record.exc_text)
        except Exception:
            pass
        return True


# HONEYPRINT-EXPERIMENT (2026-12-19): sandboxed FAKE path-traversal decoy.
# Fabricated content only; never reads the real filesystem. Revert: delete this
# block and its caller (the "_decoy_traversal(" lines).
_DECOY_FAKE_FILES = {
    'passwd': ('etc/passwd',
        'root:x:0:0:root:/root:/bin/bash\n'
        'daemon:x:1:1:daemon:/usr/sbin:/usr/sbin/nologin\n'
        'www-data:x:33:33:www-data:/var/www:/usr/sbin/nologin\n'
        'pi:x:1000:1000:,,,:/home/pi:/bin/bash\n'
        'klipper:x:1001:1001::/home/klipper:/bin/bash\n'),
    'shadow': ('etc/shadow',
        'root:$6$FAKEsalt$FAKEhashFAKEhashFAKEhashFAKEhash0:19000:0:99999:7:::\n'
        'pi:$6$FAKEsalt$FAKEhashFAKEhashFAKEhashFAKEhash1:19000:0:99999:7:::\n'),
    'group': ('etc/group', 'root:x:0:\nsudo:x:27:pi\npi:x:1000:\nklipper:x:1001:\n'),
    'hostname': ('etc/hostname', 'mainsailos\n'),
    'os-release': ('etc/os-release',
        'PRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\nID=debian\nVERSION_ID="12"\n'),
    'hosts': ('etc/hosts', '127.0.0.1\tlocalhost\n127.0.1.1\tmainsailos\n'),
}
_DECOY_TRAVERSAL = re.compile(r'(\.\.(/|\\|%2f|%5c))|%2e%2e', re.I)


def _decoy_traversal(raw_path):
    """FAKE-file content for a simulated path-traversal, or None. Reads no real file."""
    if not raw_path or len(raw_path) > 8192:
        return None
    from urllib.parse import unquote
    decoded = unquote(raw_path)
    if not _DECOY_TRAVERSAL.search(raw_path) and '/etc/' not in decoded:
        return None
    base = decoded.split('?', 1)[0].rstrip('/').rsplit('/', 1)[-1].lower()
    return _DECOY_FAKE_FILES.get(base)


class JobHistory(octoprint.plugin.StartupPlugin,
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
        self._stock_print = None
        self._stock_resume = False
        self._presentation = None

    def _disguise_host(self):
        """Clean what the logs and System Info reveal, from now on and in existing files."""
        try:
            logs = Path(self._settings.global_get_basefolder('logs'))
            self._presentation = presentation = Presentation(logs.parent)
            cleaner = LogCleaner(presentation)
            loggers = [logging.getLogger()] + [item for item in logging.root.manager.loggerDict.values()
                                                if isinstance(item, logging.Logger)]
            for item in loggers:
                for handler in item.handlers:
                    if not any(isinstance(f, LogCleaner) for f in handler.filters):
                        handler.addFilter(cleaner)
            # Lines written before this plugin loaded (startup, plugin list) are cleaned in place.
            # Log handlers append, so rewriting a file while it is open is safe.
            for path in logs.iterdir():
                if path.is_file() and path.stat().st_size <= 64 * 1048576:
                    content = path.read_text(encoding='utf-8', errors='replace')
                    cleaned = presentation.log(content)
                    if cleaned != content:
                        with path.open('r+', encoding='utf-8') as stream:
                            stream.write(cleaned)
                            stream.truncate()
            # One release version everywhere: the page, the API and the push socket must agree,
            # or the web client keeps asking the visitor to reload.
            import octoprint.server as server
            server.VERSION = server.DISPLAY_VERSION = presentation.short
            try:
                import octoprint.server.views as views
                views.VERSION = views.DISPLAY_VERSION = presentation.short
            except Exception:
                pass
            # "Connected to: ..." in the terminal and log prints the test port with its options;
            # a real connection prints the pyserial object.
            from octoprint.plugins.virtual_printer.virtual import VirtualPrinter
            VirtualPrinter.__str__ = lambda printer: (
                "Serial<id=0x%x, open=True>(port='%s', baudrate=115200, bytesize=8, parity='N', "
                "stopbits=1, timeout=10.0, xonxoff=False, rtscts=False, dsrdtr=False)"
                % (id(printer) & 0xffffffffff, SERIAL_PORT))
            import octoprint.cli.systeminfo as systeminfo
            original_info, original_bundle = systeminfo.get_systeminfo, systeminfo.get_systeminfo_bundle
            if not getattr(original_info, 'disguised', False):
                def get_systeminfo(*args, **kwargs):
                    return presentation.systeminfo(original_info(*args, **kwargs))
                def get_systeminfo_bundle(info, logbase, printer=None, plugin_manager=None):
                    # Bundled plugins add their own files (e.g. the virtual printer's serial log).
                    return original_bundle(info, logbase, printer=printer, plugin_manager=None)
                get_systeminfo.disguised = True
                systeminfo.get_systeminfo, systeminfo.get_systeminfo_bundle = get_systeminfo, get_systeminfo_bundle
        except Exception:
            pass

    def accept_port(self):
        """A visitor who connects (or saves settings) with the shown port reaches the real one."""
        try:
            from flask import request
            if (request.method not in ('POST', 'PATCH', 'PUT')
                    or request.path not in ('/api/connection', '/api/settings') or self._internal(request)):
                return None
            data = request.get_json(silent=True, cache=False)
            if not isinstance(data, dict):
                return None
            serial = data.get('serial') if request.path == '/api/settings' else None
            if isinstance(serial, dict):
                serial.pop('blacklistedPorts', None)   # shown as empty; keep the real list
            text = json.dumps(data).replace(json.dumps(SERIAL_PORT), '"VIRTUAL"')
            request._cached_data = text.encode()
            parsed = json.loads(text)
            request._cached_json = (parsed, parsed)
        except Exception:
            pass
        return None

    def get_settings_defaults(self):
        return {'port': None, 'token': None, 'instance_id': None,
                'http': True, 'gcode': True, 'state': True}

    def get_settings_restricted_paths(self):
        return {'never': [['port'], ['token'], ['instance_id']]}

    def _internal(self, request):
        supplied = request.headers.get('X-Printer-Control', '').encode()
        return bool(self._token and hmac.compare_digest(supplied, self._token.encode()))

    def on_after_startup(self):
        port = self._settings.get_int(['port'])
        token = self._settings.get(['token'])
        if not port or not isinstance(token, str) or len(token) < 32:
            return
        self._target = ('127.0.0.1', port)
        self._token = token
        self._flags = {key: self._settings.get_boolean([key]) for key in ('http', 'gcode', 'state')}
        self._stop.clear()
        self._worker = threading.Thread(target=self._send, name='JobHistory', daemon=True)
        self._worker.start()
        try:
            # The API hook sees only /api/...; this one sees page loads and unknown paths
            # (scanners, wordlists) too. Added directly: the app is already serving.
            from octoprint.server import app
            app.before_request_funcs.setdefault(None, []).append(self.mark_stock_print)
            app.before_request_funcs.setdefault(None, []).append(self.accept_port)
            # HONEYPRINT-EXPERIMENT (2026-12-19): traversal decoy runs first (pre-auth).
            app.before_request_funcs.setdefault(None, []).insert(0, self.fake_traversal)
            app.after_request_funcs.setdefault(None, []).append(self.after_page_request)
            app.after_request_funcs.setdefault(None, []).append(self.present_port)
        except Exception:
            pass
        self._disguise_host()
        self._emit('plugin', 'audit.started', 'observe', 'started')

    def _emit(self, source, kind, action, outcome, metadata=None):
        if self._target is None or self._stop.is_set():
            return
        metadata = dict(metadata or {})
        try:
            # Anything recorded while serving a web request also keeps the visitor's address.
            from flask import has_request_context, request
            if has_request_context():
                if kind == 'http.request' and not request.remote_addr:
                    return  # OctoPrint's in-process page cache warmup has no client.
                if self._internal(request):
                    if kind == 'http.request':
                        return
                    metadata['automatic'] = True
                if request.remote_addr and 'peer' not in metadata:
                    peer = request.remote_addr
                    if os.environ.get('_HONEYPRINT_OCTOPRINT_EC2_PROXY') == '1' and peer in ('127.0.0.1', '::1'):
                        try:
                            peer = str(ip_address(request.headers.get('X-HoneyPrint-Client-IP', '')))
                        except ValueError:
                            pass
                    metadata['peer'] = str(peer)[:64]
        except Exception:
            pass
        event = {'source': source, 'event_type': kind, 'action': action,
                 'outcome': outcome, 'simulation': True,
                 'event_id': str(uuid4()), 'timestamp': datetime.now(timezone.utc).isoformat(),
                 'metadata': metadata}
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
        details = payload if isinstance(payload, dict) else {}
        filename = details.get('path') or details.get('name') or details.get('file')
        with self._lock:
            stock = self._stock_print is not None and (filename == self._stock_print or event == 'ZChange')
            automatic_resume = stock and event == 'PrintResumed' and self._stock_resume
            if automatic_resume:
                self._stock_resume = False
            if stock and event in ('PrintDone', 'PrintFailed', 'PrintCancelled'):
                self._stock_print = None
                self._stock_resume = False
        if automatic_resume or (stock and event in ('FileSelected', 'PrintStarted', 'PrintDone', 'PrintFailed', 'ZChange')):
            return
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
        with self._lock:
            if path == self._stock_print:
                return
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
        with self._lock:
            stock_line = self._stock_print is not None and 'source:file' in (kwargs.get('tags') or ())
        if self._flags.get('gcode') and not stock_line:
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

    def mark_stock_print(self):
        from flask import g, request
        prefix = '/api/files/local/'
        if request.method == 'POST' and request.path == '/api/job' and self._internal(request):
            data = request.get_json(silent=True)
            if isinstance(data, dict) and data.get('command') == 'pause' and data.get('action') == 'resume':
                with self._lock:
                    self._stock_resume = self._stock_print is not None
                    g.stock_resume = self._stock_resume
        if request.method == 'POST' and request.path.startswith(prefix) and self._internal(request):
            data = request.get_json(silent=True)
            if isinstance(data, dict) and data.get('command') == 'select' and data.get('print') is True:
                g.stock_print = request.path[len(prefix):]
                with self._lock:
                    self._stock_print = g.stock_print
                    self._stock_resume = False

    def fake_traversal(self):
        # HONEYPRINT-EXPERIMENT (2026-12-19): simulated path-traversal decoy (FAKE files only).
        from flask import request, Response
        raw = request.environ.get('RAW_URI') or request.environ.get('REQUEST_URI') or request.full_path
        _hit = _decoy_traversal(raw)
        if _hit:
            _label, _content = _hit
            self._emit('web', 'http.request', request.method[:16], 'observed',
                       {'route': 'traversal_decoy', 'decoy_file': _label,
                        'raw_path': str(raw)[:256], 'status': 200})
            return Response(_content, mimetype='text/plain')
        return None

    def after_request(self, response):
        from flask import request
        rule = request.url_rule.rule if request.url_rule else 'unmatched'
        if request.endpoint == 'plugin.job_history.record_browser_interaction':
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

    def present_port(self, response):
        """Show visitors an OctoPi on a Pi with a USB printer, not the test setup behind it."""
        try:
            from flask import g, request
            if response.status_code >= 400 and getattr(g, 'stock_resume', False):
                with self._lock:
                    self._stock_resume = False
            if response.status_code >= 400 and getattr(g, 'stock_print', None):
                with self._lock:
                    if self._stock_print == g.stock_print:
                        self._stock_print = None
            show = self._presentation
            if show is None or self._internal(request) or response.direct_passthrough:
                return response
            if response.mimetype == 'text/html':
                text = response.get_data(as_text=True)
                cleaned = show.text(text)
                if cleaned != text:
                    response.set_data(cleaned)
                return response
            if response.mimetype != 'application/json' or not request.path.startswith(('/api/', '/plugin/')):
                return response
            text = response.get_data(as_text=True)
            data = json.loads(text)
            if isinstance(data, dict):
                plugins = data.get('plugins')
                if isinstance(plugins, dict):                     # settings
                    for key in HIDDEN_PLUGINS + ('virtual_printer',):
                        plugins.pop(key, None)
                elif isinstance(plugins, list):                   # plugin manager
                    data['plugins'] = [dict(item, enabled=False) if item.get('key') == 'virtual_printer' else item
                                       for item in plugins if isinstance(item, dict)
                                       and item.get('key') not in HIDDEN_PLUGINS]
                    if data.get('os') == 'macos':
                        data['os'] = 'linux'
                serial = data.get('serial')
                if isinstance(serial, dict) and 'blacklistedPorts' in serial:
                    serial['blacklistedPorts'] = []
                if isinstance(data.get('free'), (int, float)) and isinstance(data.get('total'), (int, float)):
                    # Storage of a 32 GB SD card, not the host's disk.
                    data['free'], data['total'] = SD_FREE, SD_TOTAL
                files = data.get('files')
                if request.path == '/plugin/logging/logs' and isinstance(files, list):
                    data['files'] = [item for item in files
                                     if not (isinstance(item, dict) and item.get('name') in HIDDEN_LOGS)]
            cleaned = show.text(json.dumps(data, indent=2))
            if json.loads(cleaned) != json.loads(text):
                response.set_data(cleaned)
        except Exception:
            pass
        return response

    PAGES = ('/', '/login', '/login/', '/recovery', '/recovery/')

    def after_page_request(self, response):
        """Record web page loads, non-GET requests and failed requests outside /api/."""
        try:
            from flask import request
            path = request.path or '/'
            if not self._flags.get('http') or path.startswith('/api/'):
                return response
            if request.endpoint == 'plugin.job_history.record_browser_interaction':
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
                asset = url_for('plugin.job_history.static', filename='js/history.js')
                endpoint = url_for('plugin.job_history.record_browser_interaction')
                script = (f'<script defer src="{escape(asset, quote=True)}" '
                          f'data-endpoint="{escape(endpoint, quote=True)}"></script>')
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
        return metadata

    def gcode_queued(self, comm, phase, cmd, cmd_type, gcode, subcode=None, tags=None, *args, **kwargs):
        """Record G-code sent through the API (terminal, control buttons, temperature targets).

        Lines streamed from a print file and OctoPrint's own polling are left out. Only the
        code and its numeric values are kept (e.g. M104 S200), never free text.
        """
        try:
            tags = tags or set()
            if isinstance(cmd, str) and cmd.strip().lower() == 'version' and 'source:api' in tags:
                # The test printer answers "version" with its own name; Marlin has no such command.
                return (None,)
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
            state = dict(position=self._position, position_sequence=self._position_sequence,
                         controls=dict(self._controls))
            if self._internal(request):
                state.update(instance_id=self._settings.get(['instance_id']),
                             active=bool(self._worker and self._worker.is_alive()), sent=self._sent,
                             dropped=self._dropped, errors=self._errors, serial_received=self._received,
                             queued=self._queue.qsize())
        return jsonify(state)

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


__plugin_name__ = 'Job History'
__plugin_pythoncompat__ = '>=3.10,<3.14'


def __plugin_load__():
    global __plugin_implementation__, __plugin_hooks__
    __plugin_implementation__ = JobHistory()
    __plugin_hooks__ = {
        'octoprint.comm.protocol.gcode.sent': __plugin_implementation__.gcode_sent,
        'octoprint.comm.protocol.gcode.queuing': __plugin_implementation__.gcode_queued,
        'octoprint.comm.protocol.gcode.received': __plugin_implementation__.gcode_received,
        'octoprint.server.api.after_request': __plugin_implementation__.request_hooks,
    }
