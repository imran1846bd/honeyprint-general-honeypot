"""Runnable developer-owned example; a small custom HTTP printer simulation.

This example is independent of OctoPrint and Klipper. It supports a deliberately
limited G-code subset, bounded data-only jobs and no physical device or shell execution.
Developers replace this class with their installed platform implementation.
"""

from copy import deepcopy
from pathlib import Path
from dataclasses import dataclass, field
import base64
from datetime import datetime, timezone
import hashlib
import hmac
from io import BytesIO
import json
import math
from html import escape
import os
import re
import secrets
from shutil import copyfileobj
from tempfile import NamedTemporaryFile
from core.storage_paths import artifact_root
import queue
import threading
import time

from adapters.base_adapter import AdapterError, PlatformAdapter
from adapters.custom.http import CustomHTTPServer, CustomRequestHandler
from core.profile_loader import load_profile
from telemetry.artifact_storage import ArtifactStorage
from telemetry.analysis.evidence import EvidenceReader
from telemetry.ui_capture import SCRIPT, read_observation
from core.gcode_files import safe_label, valid_gcode_name
from core.print_activity import JobScheduler
from core.stock_gcode import marlin_stock, stock_files
from urllib.parse import quote, unquote
from dashboard.classification import SCANNER_TOOLS, WORDLIST_TOOLS
from services.command_features import command_features
from plugins.simulators.printer import PrinterSimulator
from plugins.manufacturing.pipeline import STAGES, validate_stages, run_job
from plugins.manufacturing.job_intake import MAX_JOB_BYTES, job_intake
from plugins.manufacturing.build_preparation import build_preparation
from plugins.manufacturing.post_processing import post_processing
from plugins.manufacturing.inspection import inspection

# With the default (unset) upload limit, accept real slicer files up to this size, like Klipper.
DEFAULT_UPLOAD_CAP = 536870912
PAGE = Path(__file__).with_name('lab_ui.html').read_text(encoding='utf-8')
STATE_READS = ('/api/state', '/api/job', '/api/files', '/api/status')
JOB_TRANSITIONS = {'pause': (('printing',), 'paused'), 'resume': (('paused',), 'printing'),
                   'cancel': (('printing', 'paused'), 'cancelled')}
JOB_ACTIONS = {'select', 'start', *JOB_TRANSITIONS}


class RequestRejected(ValueError):
    """A request rejected with a safe, user-facing explanation."""


class UploadRejected(ValueError):
    """A refused upload, with the submitted name and reason kept for evidence."""
    def __init__(self, reason, filename=None):
        super().__init__(reason)
        self.filename = filename


def valid_digest(value):
    return isinstance(value, str) and re.fullmatch('[a-f0-9]{64}', value) is not None


def lab_stock(path):
    """Stock file as the lab's G-code interpreter accepts it (no motor-release M84)."""
    return b''.join(line for line in marlin_stock(path).splitlines(keepends=True)
                    if line.split(b';')[0].split()[:1] != [b'M84'])


@dataclass
class LabHandle:
    server: object = field(repr=False)
    profile: dict = field(repr=False)
    stages: tuple = ()
    simulator: object = field(default=None, repr=False)
    artifacts: object = field(default=None, repr=False)
    lock: object = field(default_factory=threading.RLock, repr=False)
    events: object = field(default_factory=lambda: queue.Queue(maxsize=65536), repr=False)
    stopped: object = field(default_factory=threading.Event, repr=False)
    observer_done: object = field(default_factory=threading.Event, repr=False)
    server_thread: object = field(default=None, repr=False)
    observer_thread: object = field(default=None, repr=False)
    simulation_thread: object = field(default=None, repr=False)
    evidence_lock: object = field(default_factory=threading.Lock, repr=False)
    visitor: object = field(default_factory=threading.local, repr=False)
    received: int = 0
    dropped: int = 0
    errors: int = 0
    owned_platform_resources: bool = True
    files: dict = field(default_factory=dict, repr=False)
    selected: str | None = None
    job_name: str | None = None
    job_state: str = 'idle'
    job_progress: float = 0.0
    job_generation: int = 0
    job_worker: object = field(default=None, repr=False)
    job_automatic: bool = False
    activity: object = field(default=None, repr=False)

    def __post_init__(self):
        self.simulator = PrinterSimulator(self.profile)

    @property
    def position(self):
        return self.simulator.motion.position

    def emit(self, kind, action, outcome, metadata=None, *, source='custom'):
        peer = getattr(self.visitor, 'address', None)
        if peer and not (metadata or {}).get('peer'):
            metadata = dict(metadata or {}, peer=peer)
        if (metadata or {}).get('automatic'):
            return
        if self.job_automatic and (
            (kind == 'printer.job' and action in ('start', 'complete', 'failed', 'progress'))
            or (kind == 'printer.state' and action == 'poll' and self.job_state in ('printing', 'paused'))
            or (threading.current_thread() is self.job_worker and kind in ('manufacturing.stage', 'printer.command'))
        ):
            return
        try:
            # Wait briefly for the collector instead of dropping evidence during bursts.
            self.events.put({'source': source, 'event_type': kind, 'action': action,
                             'timestamp': datetime.now(timezone.utc).isoformat(),
                             'outcome': outcome, 'simulation': True, 'metadata': metadata or {}}, timeout=2)
        except queue.Full:
            with self.evidence_lock:
                self.dropped += 1

    def save_files(self, files):
        root = self.artifacts.root
        with NamedTemporaryFile(dir=root, delete=False) as pending:
            path = Path(pending.name)
            try:
                pending.write(json.dumps(files).encode('utf-8'))
                pending.flush()
                os.fsync(pending.fileno())
                path.replace(root / '.files.json')
            finally:
                path.unlink(missing_ok=True)
        self.files = files
        directory = os.open(root, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def printer_state(self):
        return dict(self.simulator.snapshot(), printer_name=self.profile['name'],
                    job_state=self.job_state, job_name=self.job_name, job_progress=self.job_progress)

    def job_status(self):
        return {'state': self.job_state, 'filename': self.job_name,
                'selected': self.selected, 'progress': self.job_progress}

    def simulate_idle(self):
        previous = time.monotonic()
        last_poll = previous
        last_readings = None
        while not self.stopped.wait(0.25):
            now = time.monotonic()
            elapsed, previous = min(now - previous, 1), now
            with self.lock:
                if self.job_state == 'paused':
                    self.simulator.hotend.step(elapsed)
                    self.simulator.bed.step(elapsed)
                elif self.job_state != 'printing':
                    self.simulator.step(elapsed)
                if self.job_state != 'printing' and now - last_poll >= 1:
                    state = self.printer_state()
                    readings = (round(state['temperature'], 1), round(state['bed_temperature'], 1),
                                tuple(round(axis, 2) for axis in state['position'].values()))
                    if readings != last_readings:
                        self.emit('printer.state', 'poll', 'observed', state)
                        last_readings = readings
                    last_poll = now

    def run_selected_job(self, automatic=False):
        with self.lock:
            name = self.selected
            if not name or self.artifacts is None:
                raise RequestRejected('Select an uploaded file before starting a print')
            if self.job_state in ('printing', 'paused'):
                raise RequestRejected('A print is already active')
            if not self.simulator.powered:
                raise RequestRejected('The printer is offline')
            try:
                content = self.artifacts.read(self.files[name], max_bytes=MAX_JOB_BYTES)
                prepared = build_preparation(job_intake(content, name=name), self.simulator)
            except ValueError:
                raise RequestRejected('The file exceeds the job limits or contains unsupported G-code') from None
            commands = prepared['commands']
            self.job_name = name
            self.job_progress = 0.0
            self.job_automatic = automatic
            self.job_state = 'printing'
            self.simulator.print_layers.clear()
            self.job_generation += 1
            generation = self.job_generation
            self.emit('printer.job', 'start', 'accepted', {'filename': name})
            if not automatic:
                for stage in ('job_intake', 'build_preparation'):
                    self.emit('manufacturing.stage', stage, 'completed', {'filename': name, 'sha256': prepared['sha256']})

        def work():
            try:
                for index, command in enumerate(commands, 1):
                    started = False
                    origin = None
                    distance = 0.0
                    while not self.stopped.is_set():
                        with self.lock:
                            if generation != self.job_generation or self.job_state == 'cancelled': return
                            if self.job_state != 'paused':
                                if not started:
                                    origin = dict(self.simulator.motion.position)
                                    response = self.simulator.command(command)
                                    distance = math.dist(origin.values(), self.simulator.motion.target.values())
                                    started = True
                                    self.emit('printer.command', 'execute', 'accepted',
                                              {'filename': name, 'line': index, **command_features(command),
                                               'gcode': response['gcode']},
                                              source='gcode')
                                    if not self.simulator.powered:
                                        self.job_state = 'cancelled'
                                        self.emit('printer.job', 'cancel', 'observed',
                                                  dict(self.job_status(), reason='Emergency stop'))
                                        return
                                self.simulator.step(0.1)
                                remaining = math.dist(self.simulator.motion.position.values(),
                                                      self.simulator.motion.target.values())
                                fraction = max(0.0, min(1.0, 1.0 - remaining / distance)) if distance else 1.0
                                self.job_progress = ((index - 1) + fraction) * 100.0 / len(commands)
                                self.emit('printer.job', 'progress', 'observed',
                                          {'filename': name, 'progress': self.job_progress,
                                           'state': self.job_state,
                                           'position': dict(self.simulator.motion.position),
                                           'temperature': self.simulator.hotend.temperature,
                                           'bed_temperature': self.simulator.bed.temperature})
                                if remaining <= 1e-6: break
                        self.stopped.wait(0.1)
                    if self.stopped.is_set(): return
                with self.lock:
                    if generation != self.job_generation or self.job_state == 'cancelled': return
                    self.emit('manufacturing.stage', 'build_execution', 'completed', {'filename': name})
                    if 'post_processing' in self.stages:
                        result = post_processing(dict(prepared, stage='build_execution',
                                                      executed_commands=len(commands)), self.simulator)
                        self.emit('manufacturing.stage', 'post_processing', 'completed', {'filename': name})
                        if 'inspection' in self.stages:
                            checks = inspection(result, self.simulator)['inspection']
                            outcome = 'completed' if checks['passed'] else 'failed'
                            self.emit('manufacturing.stage', 'inspection', outcome,
                                      {'filename': name, 'checks': checks['checks']})
                    self.job_progress = 100.0
                    self.job_state = 'complete'
                    self.emit('printer.job', 'complete', 'observed',
                              {'filename': name, 'progress': self.job_progress,
                               'position': dict(self.simulator.motion.position)})
            except (ValueError, OSError, IndexError):
                with self.lock:
                    if generation != self.job_generation or self.job_state == 'cancelled': return
                    self.job_state = 'error'
                    self.emit('printer.job', 'failed', 'observed',
                              {'filename': name, 'progress': self.job_progress})
                    self.emit('manufacturing.stage', 'build_execution', 'failed', {'filename': name})

        self.job_worker = threading.Thread(target=work, daemon=True)
        self.job_worker.start()


class LabAdapter(PlatformAdapter):
    platform_id = 'custom_lab'

    def __init__(self, *, runtime_dir=None, artifact_settings=None):
        from core.runtime_settings import resolve_settings
        self._settings = resolve_settings(artifact_settings)
        self._profile = self._handle = self._artifacts = self._control_token = None
        self._runtime_dir = Path(runtime_dir) if runtime_dir is not None else None

    def capabilities(self):
        return {'deployment': ['managed'], 'simulators': ['lab_sim'],
                'services': ['web_port'], 'stages': list(STAGES),
                'recipes': {'managed': 'lab_managed'}}

    def validate(self, cfg, context):
        if cfg['deployment'] != 'managed' or cfg['simulation'] != 'lab_sim':
            raise AdapterError('Custom example supports managed lab_sim only')
        load_profile(cfg['printer_profile'])
        validate_stages(cfg.get('stages', ()))

    def prepare(self, plan):
        if self._handle and not self._handle.stopped.is_set():
            raise AdapterError('Custom instance is already running')
        self._profile = load_profile(plan['config']['printer_profile'])
        if plan['config'].get('stages') and self._runtime_dir is None:
            raise AdapterError('Manufacturing requires an artifact directory')
        if self._runtime_dir is not None:
            # Uploads need the evidence store whether or not manufacturing stages are enabled.
            # Default limits mean "no fixed limit", as on Klipper; explicit settings still apply.
            settings = self._settings
            self._artifacts = ArtifactStorage(artifact_root(self._runtime_dir,settings) / plan['config']['id'],
                max_bytes=None if settings['artifact_max_total_bytes'] == 104857600 else settings['artifact_max_total_bytes'],
                max_artifacts=settings['artifact_max_files'],
                max_file_bytes=None if settings['artifact_max_file_bytes'] == 1048576 else settings['artifact_max_file_bytes'])

    def seed_stock(self, handle):
        """Give the printer the files of a used machine; files already present are left as they are."""
        if handle.artifacts is None:
            return
        files = dict(handle.files)
        for path in stock_files():
            if path.name not in files:
                files[path.name] = handle.artifacts.store(lab_stock(path))['sha256']
        if files != handle.files:
            handle.save_files(files)

    def start_activity(self, handle):
        """Run stock jobs on the printer's own job path, so it looks used."""
        def state():
            with handle.lock:
                busy = handle.job_state in ('printing', 'paused')
                return (bool(handle.simulator.powered), busy, handle.job_name if busy else None,
                        handle.job_state == 'paused')

        def start_print(name):
            with handle.lock:
                if name not in handle.files:
                    return False
                handle.selected = name
                try:
                    handle.run_selected_job(automatic=True)
                except RequestRejected:
                    return False
                return True

        def resume_print(name):
            with handle.lock:
                if handle.job_state != 'paused' or handle.job_name != name:
                    return False
                handle.job_state = 'printing'
                handle.emit('printer.job', 'resume', 'observed', dict(handle.job_status(), automatic=True))
                return True

        handle.activity = JobScheduler(handle.stopped, state, start_print, lambda name: None, name='custom',
                                       resume_print=resume_print)
        handle.activity.start()

    def load_files(self, handle, instance_id):
        if handle.artifacts is None:
            return
        root = handle.artifacts.root
        index = root / '.files.json'
        if index.exists():
            files = json.loads(index.read_bytes())
            if not isinstance(files, dict) or any(not valid_gcode_name(name) or not valid_digest(digest)
                                                  for name, digest in files.items()):
                raise AdapterError('Custom file index is invalid')
            handle.files = files
            return
        # Earlier releases kept filenames only in accepted upload evidence.
        database = self._runtime_dir / self._settings['evidence_db_name']
        if not database.is_file():
            return
        files = {}
        with EvidenceReader(database, timeout=self._settings['sqlite_busy_timeout_seconds']) as evidence:
            cursor = 0
            while rows := evidence.read_events(after_sequence=cursor, limit=1000,
                                               instance_id=instance_id, event_type='file.artifact'):
                cursor = rows[-1]['sequence']
                for row in rows:
                    event = row['event']
                    if (event['platform'], event['action'], event['outcome']) != ('custom_lab', 'upload', 'accepted'):
                        continue
                    metadata = event.get('metadata', {})
                    name, digest = metadata.get('filename'), metadata.get('sha256')
                    if valid_gcode_name(name) and valid_digest(digest) and (root / f'{digest}.gcode').is_file():
                        files[name] = digest
        if files:
            handle.save_files(files)

    def launch_or_attach(self, plan):
        if self._profile is None: raise AdapterError('Custom instance is not prepared')
        adapter = self
        class Handler(CustomRequestHandler):
            server_version = 'nginx/1.18.0'
            sys_version = ''

            def setup(self):
                super().setup()
                adapter._handle.visitor.address = str(self.client_address[0])[:64]

            def finish(self):
                adapter._handle.visitor.address = None
                super().finish()

            def from_console(self):
                supplied = self.headers.get('X-HoneyPrint-Control') if self.headers else None
                token = adapter._control_token
                return bool(token and isinstance(supplied, str) and hmac.compare_digest(supplied, token))

            def record(self, kind, action, outcome, metadata):
                # The SSH/Telnet/MQTT consoles drive the lab with a private token; their own
                # requests are recorded by the consoles, not as web visits.
                if kind == 'http.request' and self.from_console():
                    return
                # Only the lab page's own background refresh (twice a second) is left out. The same
                # read from anything else (curl, a script, a scanner) is evidence.
                if (kind == 'http.request' and action in ('GET', 'HEAD') and metadata.get('status', 0) < 400
                        and metadata.get('route') in STATE_READS
                        and (self.headers.get('Referer') or '').startswith(f"http://{self.headers.get('Host', '')}/")
                        and not any(tool in metadata.get('user_agent', '').lower()
                                    for tool in SCANNER_TOOLS + WORDLIST_TOOLS)):
                    return
                adapter._handle.emit(kind, action, outcome, metadata)

            def respond(self, code, data=None, content_type='application/json'):
                body = json.dumps(data).encode() if content_type == 'application/json' else data
                self.send_response(code)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(body)))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.end_headers()
                if self.command != 'HEAD':
                    self.wfile.write(body)

            def do_HEAD(self):
                self.do_GET()

            def do_GET(self):
                h = adapter._handle
                route = self.route
                if route == '/':
                    page = PAGE.replace('__PRINTER_NAME__', escape(h.profile['name']))
                    self.respond(200, page.encode(), 'text/html; charset=utf-8')
                elif route == '/assets/vendor-3f9c1a7e.js':
                    self.respond(200, SCRIPT, 'text/javascript; charset=utf-8')
                elif route == '/favicon.ico':
                    # Every browser asks for it; a 404 would look like a scan of the printer.
                    self.send_response(204)
                    self.send_header('Cache-Control', 'max-age=86400')
                    self.end_headers()
                elif route in STATE_READS:
                    with h.lock:
                        if route == '/api/state':
                            data = h.printer_state()
                        elif route == '/api/job':
                            data = h.job_status()
                        elif route == '/api/files':
                            data = {'files': sorted(h.files)}
                        else:
                            data = {'printer': h.printer_state(), 'job': h.job_status(),
                                    'files': sorted(h.files)}
                    self.respond(200, data)
                elif route.startswith('/api/files/'):
                    self.download(h, unquote(route[len('/api/files/'):]))
                else:
                    self.respond(404, {'error': 'Unknown endpoint'})

            def download(self, h, name):
                with h.lock:
                    digest = h.files.get(name)
                if digest is None:
                    self.respond(404, {'error': 'Unknown file'})
                    return
                try:
                    with h.artifacts.open_verified(digest) as (content, size):
                        self.send_response(200)
                        self.send_header('Content-Type', 'text/plain; charset=utf-8')
                        self.send_header('Content-Disposition', "attachment; filename*=UTF-8''" + quote(name, safe=''))
                        self.send_header('Content-Length', str(size))
                        self.send_header('Cache-Control', 'no-store')
                        self.send_header('X-Content-Type-Options', 'nosniff')
                        self.end_headers()
                        if self.command != 'HEAD':
                            copyfileobj(content, self.wfile, 65536)
                except (OSError, ValueError):
                    if self.status is not None:
                        raise
                    self.respond(500, {'error': 'Stored file is unavailable'})

            def do_POST(self):
                h = adapter._handle
                route = self.route
                if route not in ('/api/command', '/api/job', '/api/preheat', '/api/files', '/api/stats/collect'):
                    self.respond(404, {'error': 'Unknown endpoint'})
                    return
                if route != '/api/stats/collect' and adapter._handle.activity is not None:
                    adapter._handle.activity.visitor_active()
                length = 0
                upload_name = None
                request_digest = None
                evidence = {}
                action = 'execute'
                try:
                    if route == '/api/stats/collect':
                        event = read_observation(self)
                        h.emit(event['event_type'], event['action'], event['outcome'],
                               event['metadata'], source=event['source'])
                        self.respond(200, {})
                        return
                    length = self.content_length()
                    if length < 1:
                        raise ValueError('Request body is required')
                    if route == '/api/files':
                        upload_limit = adapter._settings['upload_max_bytes']
                        if upload_limit == 1048576:
                            upload_limit = DEFAULT_UPLOAD_CAP
                        if h.artifacts is not None and h.artifacts.max_file_bytes is not None:
                            upload_limit = min(upload_limit, h.artifacts.max_file_bytes)
                        if self.headers.get_content_type() == 'application/octet-stream':
                            upload_name = unquote(self.headers.get('X-Gcode-Filename', ''), errors='strict')
                            if length > upload_limit:
                                raise OverflowError()
                            self.validate_upload(h, upload_name)
                            with NamedTemporaryFile(dir=h.artifacts.root, prefix='.upload-') as content:
                                self.read_body(length, content, timeout=60)
                                content.flush()
                                try:
                                    artifact = h.artifacts.store_file(content.name, 0, length)
                                except ValueError as error:
                                    raise UploadRejected(str(error), upload_name) from None
                            self.accept_upload(h, upload_name, artifact)
                            return
                        # Existing JSON clients send plain text or base64. Keep that path
                        # bounded in memory; the browser and large uploads use raw bytes.
                        if length > min(upload_limit, MAX_JOB_BYTES) * 6 + 512:
                            raise OverflowError()
                    else:
                        limit = adapter._settings['upload_max_bytes' if route == '/api/job' else 'request_max_bytes']
                        if length > limit:
                            raise OverflowError()
                    body = BytesIO()
                    self.read_body(length, body)
                    if route == '/api/files':
                        request_digest = hashlib.sha256(body.getbuffer()).hexdigest()
                    data = json.loads(body.getvalue())
                    if not isinstance(data, dict):
                        raise ValueError('Expected a JSON object')
                    if route == '/api/preheat':
                        action = 'preheat'
                        if data:
                            raise ValueError('Preheat expects an empty JSON object')
                        response = self.preheat(h)
                    elif route == '/api/files':
                        upload_name = data.get('name')
                        self.validate_upload(h, upload_name)
                        artifact = self.store_json_upload(h, data, min(upload_limit, MAX_JOB_BYTES))
                        self.accept_upload(h, upload_name, artifact)
                        return
                    elif route == '/api/job':
                        action = data.get('command', 'submit')
                        response = self.job(h, data)
                    else:
                        evidence = command_features(data.get('command', '')[:4096]) if isinstance(data.get('command'), str) else {}
                        response = self.command_printer(h, data, evidence)
                    with h.lock:
                        h.emit('printer.state', 'update', 'observed', h.printer_state())
                except (OverflowError, TimeoutError, ValueError, TypeError, RecursionError, OSError) as error:
                    if self.status is not None:
                        raise
                    if isinstance(error, OverflowError):
                        code, reason = 413, 'Request exceeds the configured limit'
                    elif isinstance(error, TimeoutError):
                        code, reason = 408, 'Request body timed out'
                    elif isinstance(error, OSError):
                        code, reason = 500, 'Request could not be processed'
                    elif isinstance(error, (UploadRejected, RequestRejected)):
                        code, reason = 400, str(error)
                    else:
                        code, reason = 400, 'Unsupported or invalid request'
                    self.reject(h, route, action, code, reason, length, upload_name, request_digest, evidence)
                    return
                self.respond(200, response)

            def validate_upload(self, h, name):
                if not valid_gcode_name(name):
                    raise UploadRejected('Use a G-code filename ending in .gcode, .gco, .g or .nc', name)
                if h.artifacts is None:
                    raise UploadRejected('Evidence storage is unavailable', name)

            def store_json_upload(self, h, data, limit):
                fields = set(data) - {'name'}
                try:
                    if fields == {'gcode_base64'}:
                        content = base64.b64decode(data['gcode_base64'], validate=True)
                    elif fields == {'gcode'} and isinstance(data['gcode'], str):
                        content = data['gcode'].encode()
                    else:
                        raise ValueError()
                except (ValueError, TypeError):
                    raise UploadRejected('Invalid G-code content', data['name']) from None
                if not content or b'\0' in content:
                    raise UploadRejected('Select a nonempty G-code text file', data['name'])
                if len(content) > limit:
                    raise OverflowError()
                return h.artifacts.store(content)

            def accept_upload(self, h, name, artifact):
                with h.lock:
                    h.save_files({**h.files, name: artifact['sha256']})
                    h.emit('file.artifact', 'upload', 'accepted', {'filename': name, **artifact})
                self.respond(200, {'name': name, 'size_bytes': artifact['size_bytes']})

            def reject(self, h, route, action, code, reason, length, name, digest, evidence):
                if route == '/api/files':
                    metadata = {'reason': reason, 'status': code, 'request_bytes': length}
                    if isinstance(name, str):
                        metadata['filename'] = name if valid_gcode_name(name) else safe_label(name)
                    if digest:
                        metadata['request_sha256'] = digest
                    h.emit('file.artifact', 'upload', 'rejected', metadata)
                elif route == '/api/job':
                    action = action if isinstance(action, str) and action in JOB_ACTIONS else 'submit'
                    h.emit('printer.job', action, 'rejected', {'reason': reason})
                elif route in ('/api/command', '/api/preheat'):
                    h.emit('printer.command', action, 'rejected', dict(evidence, reason=reason))
                self.respond(code, {'error': reason})

            def preheat(self, h):
                with h.lock:
                    candidate = deepcopy(h.simulator)
                    candidate.command(f"M104 S{adapter._settings['preheat_hotend_c']}")
                    if candidate.heated_bed:
                        candidate.command(f"M140 S{adapter._settings['preheat_bed_c']}")
                    h.simulator = candidate
                    h.emit('printer.command', 'preheat', 'accepted',
                           {'target_c': candidate.hotend.target, 'bed_target_c': candidate.bed.target})
                    return candidate.snapshot()

            def job(self, h, data):
                with h.lock:
                    if 'command' not in data:
                        return self.submit_job(h, data)
                    action = data['command']
                    if action == 'select':
                        name = data.get('filename')
                        if set(data) != {'command', 'filename'} or not valid_gcode_name(name) or name not in h.files:
                            raise RequestRejected('Choose an uploaded file')
                        if h.job_state in ('printing', 'paused'):
                            raise RequestRejected('Finish or cancel the active print before selecting a file')
                        h.selected = name
                        h.job_name = None
                        h.job_state = 'idle'
                        h.job_progress = 0.0
                    elif action == 'start' and set(data) == {'command'}:
                        h.run_selected_job()
                    elif isinstance(action, str) and action in JOB_TRANSITIONS and set(data) == {'command'}:
                        expected, new_state = JOB_TRANSITIONS[action]
                        if h.job_state not in expected:
                            raise RequestRejected(f'Cannot {action} a job in state {h.job_state}')
                        h.job_state = new_state
                        if action == 'cancel':
                            h.job_generation += 1
                            h.simulator.motion.target = dict(h.simulator.motion.position)
                    else:
                        raise RequestRejected('Unknown job command')
                    if action != 'start':
                        h.emit('printer.job', action, 'accepted', dict(h.job_status(), filename=h.selected))
                    return {'command': action, 'state': h.job_state, 'filename': h.selected}

            def submit_job(self, h, data):
                if set(data) != {'gcode'} or not isinstance(data['gcode'], str) or h.artifacts is None:
                    raise RequestRejected('Provide G-code for the job')
                if h.job_state in ('printing', 'paused'):
                    raise RequestRejected('A print is already active')
                content = data['gcode'].encode()
                candidate = deepcopy(h.simulator)
                result, events = run_job(content, candidate, h.stages)
                artifact = h.artifacts.store(content)
                h.simulator = candidate
                h.emit('file.artifact', 'submit', 'accepted', artifact)
                h.emit('printer.job', 'submit', 'accepted', artifact)
                for event in events:
                    h.emit('manufacturing.stage', event['stage'], event['outcome'], artifact)
                response = {'sha256': result['sha256'], 'stage': result['stage']}
                if 'inspection' in result:
                    response['inspection'] = result['inspection']
                return response

            def command_printer(self, h, data, evidence):
                if set(data) != {'command'} or not isinstance(data['command'], str):
                    raise RequestRejected('Provide one G-code command')
                with h.lock:
                    code = evidence.get('gcode')
                    active = h.job_state in ('printing', 'paused')
                    if active and code not in ('M105', 'M104', 'M140', 'M112'):
                        raise RequestRejected('The active print controls motion')
                    try:
                        response = h.simulator.command(data['command'])
                    except ValueError as error:
                        raise RequestRejected(str(error)) from None
                    h.emit('printer.command', 'execute', 'accepted', dict(evidence, gcode=response['gcode']))
                    if active and code == 'M112':
                        h.job_generation += 1
                        h.job_state = 'cancelled'
                        h.emit('printer.job', 'cancel', 'observed', dict(h.job_status(), reason='Emergency stop'))
                    elif not active:
                        h.simulator.step(1.0)
                    return response
        # Threaded, so a large upload does not block the page's live status requests.
        self._control_token = secrets.token_hex(32)
        if self._runtime_dir is not None:
            token_file = self._runtime_dir / plan['config']['id'] / 'control_token'
            token_file.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, 'w') as handle:
                handle.write(self._control_token)
        server = CustomHTTPServer(('127.0.0.1', plan['config']['services']['web_port']), Handler)
        try:
            handle = LabHandle(server, self._profile, stages=tuple(plan['config'].get('stages', ())),
                               artifacts=self._artifacts)
            self.load_files(handle, plan['config']['id'])
            self.seed_stock(handle)
        except Exception:
            server.server_close()
            raise
        self._handle = handle
        handle.server_thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.1}, daemon=True)
        handle.server_thread.start()
        handle.simulation_thread = threading.Thread(target=handle.simulate_idle, daemon=True)
        handle.simulation_thread.start()
        if self._settings['activity_enabled'] and self._profile['heated_bed'] and handle.artifacts is not None:
            self.start_activity(handle)
        handle.emit('printer.state', 'start', 'operational')
        return handle

    def health(self, handle):
        self._check(handle)
        with handle.evidence_lock:
            return {'ready': bool(not handle.stopped.is_set() and handle.server_thread.is_alive()
                                  and handle.simulation_thread.is_alive()
                                  and handle.observer_thread and handle.observer_thread.is_alive()
                                  and handle.received > 0 and handle.errors == 0 and handle.dropped == 0),
                    'observed': handle.received, 'dropped': handle.dropped, 'errors': handle.errors}

    def observe(self, handle, sink):
        self._check(handle)
        def consume():
            while not handle.observer_done.is_set() or not handle.events.empty():
                try: event = handle.events.get(timeout=0.1)
                except queue.Empty: continue
                try:
                    accepted = sink(event)
                    with handle.evidence_lock:
                        handle.received += 1
                        if accepted is False: handle.dropped += 1
                except Exception:
                    with handle.evidence_lock: handle.errors += 1
                finally: handle.events.task_done()
        handle.observer_thread = threading.Thread(target=consume, daemon=True)
        handle.observer_thread.start()

    def _check(self, handle):
        if handle is not self._handle: raise AdapterError('Custom handle belongs to another adapter')

    def stop(self, handle, *, owned_only=True):
        self._check(handle)
        if owned_only is not True: raise AdapterError('External resource control is unsupported')
        if handle.stopped.is_set(): return
        if handle.server_thread and handle.server_thread.is_alive():
            handle.server.shutdown()
        handle.stopped.set()
        handle.server.server_close()
        if handle.server_thread and handle.server_thread.ident is not None:
            handle.server_thread.join(timeout=3)
        for worker in (handle.simulation_thread, handle.job_worker, handle.activity and handle.activity.thread):
            if worker:
                worker.join()
        handle.observer_done.set()
        if handle.observer_thread:
            handle.observer_thread.join(timeout=3)
            if handle.observer_thread.is_alive(): raise AdapterError('Custom observer did not stop')
        self._profile = None
        if handle.dropped or handle.errors:
            raise AdapterError('Custom evidence was not fully delivered')

    def cleanup_prepared(self, plan):
        if self._handle and not self._handle.stopped.is_set(): self.stop(self._handle)
        self._profile = None
