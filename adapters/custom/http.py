"""HTTP request accounting shared by the custom lab and its HTTP bridge."""

from http.server import BaseHTTPRequestHandler
import re
import socket
import threading
import time

from core.gcode_files import safe_label
from core.quiet_http import QuietThreadingHTTPServer


class CustomHTTPServer(QuietThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, *args):
        self.active = set()
        self.active_lock = threading.Lock()
        super().__init__(*args)

    def process_request(self, request, client_address):
        with self.active_lock:
            self.active.add(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            with self.active_lock:
                self.active.discard(request)
            raise

    def shutdown_request(self, request):
        with self.active_lock:
            self.active.discard(request)
        super().shutdown_request(request)

    def server_close(self):
        # Unblock incomplete headers/bodies before joining handlers and draining evidence.
        with self.active_lock:
            for request in self.active:
                try:
                    request.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        super().server_close()


class CustomRequestHandler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(3)
        self.started = time.monotonic()
        self.status = None

    def log_message(self, *args):
        pass

    def send_response(self, code, message=None):
        self.status = code
        super().send_response(code, message)

    def handle(self):
        try:
            super().handle()
        finally:
            self.record_request()

    def record_request(self):
        raw = getattr(self, 'raw_requestline', b'') or b''
        metadata = {'peer': self.client_address[0], 'port': self.server.server_port,
                    'duration_ms': int((time.monotonic() - self.started) * 1000)}
        if self.status is None and not getattr(self, 'command', None):
            self.record('network.connection', 'connect', 'invalid' if raw else 'no_data',
                        dict(metadata, service='http', bytes_received=len(raw)))
            return
        action = getattr(self, 'command', '') or ''
        route = self.route if hasattr(self, 'path') else 'malformed'
        if not re.fullmatch(r'[A-Za-z]{1,24}', action):
            action = 'INVALID'
        metadata.update(route='root' if route == '/' else safe_label(route, 160, path=True),
                        status=self.status or 499)
        metadata.update(getattr(self, 'response_metadata', {}))
        agent = (getattr(self, 'headers', None) or {}).get('User-Agent')
        if agent:
            metadata['user_agent'] = safe_label(agent, 160, path=True)
        self.record('http.request', action.upper(), 'observed', metadata)

    @property
    def route(self):
        return self.path.partition('?')[0].partition('#')[0]

    def content_length(self):
        lengths = self.headers.get_all('Content-Length', [])
        if 'Transfer-Encoding' in self.headers or len(lengths) > 1:
            raise ValueError('Unsupported request framing')
        if not lengths:
            return 0
        if not re.fullmatch(r'[0-9]{1,16}', lengths[0]):
            raise ValueError('Invalid Content-Length')
        return int(lengths[0])

    def read_body(self, length, output, *, timeout=10):
        deadline = time.monotonic() + timeout
        try:
            while length:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('Request body timed out')
                self.connection.settimeout(min(3, remaining))
                chunk = self.rfile.read1(min(length, 65536))
                if not chunk:
                    raise ValueError('Incomplete request body')
                output.write(chunk)
                length -= len(chunk)
        finally:
            self.connection.settimeout(3)
