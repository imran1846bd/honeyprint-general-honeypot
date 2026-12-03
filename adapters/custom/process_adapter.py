"""Run a developer-selected trusted HTTP server behind the framework evidence bridge.

This is a process owner and HTTP proxy, not a sandbox for untrusted source code.
The entry file binds HONEYPRINT_HOST/HONEYPRINT_PORT and echoes its private
HONEYPRINT_INSTANCE_TOKEN as X-HoneyPrint-Instance on its health endpoint.
"""
import http.client
from contextlib import closing
from io import BytesIO
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit, urlunsplit
from adapters.base_adapter import AdapterError,PlatformAdapter
from adapters.custom.http import CustomHTTPServer, CustomRequestHandler
from core.profile_loader import load_profile
from telemetry.ui_capture import SCRIPT, read_observation


class CustomProcessAdapter(PlatformAdapter):
    platform_id='custom'
    owned_platform_resources=True
    def __init__(self,*,entry,python=None,health_path='/',runtime_dir=None,common_settings=None):
        from core.runtime_settings import resolve_settings
        self.common_settings=resolve_settings(common_settings)
        self.entry=Path(entry).absolute();self.python=Path(python or sys.executable).absolute()
        self.health_path=health_path;self.runtime_dir=Path(runtime_dir or '.honeyprint')
        self.process=None;self.server=None;self.thread=None;self.log_thread=None
        self.sink=None;self.failed=False;self.token=None
    def capabilities(self):
        return {'deployment':['managed'],'simulators':['custom_process'],'services':['web_port'],
                'stages':[],'recipes':{'managed':'custom_process_managed'}}
    def validate(self,cfg,context):
        if not self.entry.is_file() or self.entry.suffix!='.py' or not self.python.is_file():
            raise AdapterError('Custom entry file and Python interpreter must exist')
        if not self.health_path.startswith('/') or len(self.health_path)>256 or '\r' in self.health_path or '\n' in self.health_path:
            raise AdapterError('Custom health path is invalid')
        load_profile(cfg['printer_profile'])
    def prepare(self,plan):
        self.validate(plan['config'],{})
        if self.process is not None:raise AdapterError('Custom code instance already prepared')
        self.profile=load_profile(plan['config']['printer_profile'])
        self.log=self.runtime_dir/plan['instance_id']/'custom.log'
        self.log.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        self.token=secrets.token_urlsafe(32);self.failed=False
        self.front_port=plan['config']['services']['web_port']
        with socket.socket() as probe:
            probe.bind(('127.0.0.1',0));self.backend_port=probe.getsockname()[1]
    def _start_backend(self):
        environment=dict(os.environ,HONEYPRINT_HOST='127.0.0.1',HONEYPRINT_PORT=str(self.backend_port),
                         HONEYPRINT_INSTANCE_TOKEN=self.token,HONEYPRINT_PROFILE_JSON=json.dumps(self.profile))
        self.process=subprocess.Popen([str(self.python),'-u',str(self.entry)],cwd=self.entry.parent,
                                      env=environment,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT,start_new_session=True)
        def capture_log():
            with self.log.open('wb') as output:
                os.chmod(self.log,0o600)
                while True:
                    data=self.process.stdout.read1(4096)
                    if not data:break
                    if output.tell()+len(data)>1048576:output.seek(0);output.truncate()
                    output.write(data);output.flush()
        self.log_thread=threading.Thread(target=capture_log,daemon=True);self.log_thread.start()
    def _connection(self, timeout):
        return http.client.HTTPConnection('127.0.0.1', self.backend_port, timeout=timeout)
    def _target_path(self, path):
        return path
    def _backend_url(self):
        return urlsplit(f'http://127.0.0.1:{self.backend_port}')
    def _redirect(self, value):
        target = urlsplit(value)
        backend = self._backend_url()
        if target.netloc:
            scheme = target.scheme or backend.scheme
            default = 443 if scheme == 'https' else 80
            if (scheme, target.hostname, target.port or default) != (
                    backend.scheme, backend.hostname, backend.port or default):
                return value
        elif target.scheme or not target.path.startswith('/') or target.path.startswith('//'):
            return value
        prefix = backend.path.rstrip('/')
        path = target.path or '/'
        if prefix and (path == prefix or path.startswith(prefix + '/')):
            path = path[len(prefix):] or '/'
        return urlunsplit(('', '', path, target.query, target.fragment))
    def record(self, kind, action, outcome, metadata):
        if self.sink is None:
            return
        try:
            source = 'webui' if kind == 'ui.interaction' else 'custom'
            if self.sink({'source': source, 'event_type': kind, 'action': action, 'outcome': outcome,
                          'simulation': self.owned_platform_resources, 'metadata': metadata}) is False:
                self.failed = True
        except Exception:
            self.failed = True
    def launch_or_attach(self,plan):
        try:
            self._start_backend()
            adapter=self
            class Handler(CustomRequestHandler):
                forwarded_request_headers = (
                    'Content-Type', 'Content-Encoding', 'Authorization', 'Cookie', 'Accept',
                    'Accept-Language', 'User-Agent', 'Origin', 'Range', 'If-Range', 'If-None-Match',
                    'If-Modified-Since', 'If-Match', 'If-Unmodified-Since',
                    'Access-Control-Request-Method', 'Access-Control-Request-Headers',
                )
                forwarded_response_headers = frozenset((
                    'content-type', 'content-disposition', 'content-encoding', 'content-language',
                    'content-range', 'accept-ranges', 'cache-control', 'expires', 'etag',
                    'last-modified', 'set-cookie', 'location', 'retry-after', 'vary',
                    'www-authenticate', 'allow', 'content-security-policy', 'x-content-type-options',
                    'x-frame-options', 'referrer-policy', 'permissions-policy',
                ))

                def do_GET(self): self.forward()
                def do_HEAD(self): self.forward()
                def do_POST(self): self.forward()
                def do_PUT(self): self.forward()
                def do_PATCH(self): self.forward()
                def do_DELETE(self): self.forward()
                def do_OPTIONS(self): self.forward()

                def record(self, kind, action, outcome, metadata):
                    adapter.record(kind, action, outcome, metadata)

                def record_request(self):
                    if self.status is not None:
                        self.response_metadata = {
                            'request_bytes': getattr(self, 'request_bytes', 0),
                            'response_bytes': getattr(self, 'response_bytes', 0),
                        }
                    super().record_request()

                def forward(self):
                    try:
                        if not self.path.startswith('/') or len(self.path) > 8192:
                            raise ValueError()
                        if self.route == '/honeyprint-interactions.js' and self.command in ('GET', 'HEAD'):
                            self.finish_response(200, SCRIPT, [('Content-Type', 'text/javascript; charset=utf-8')])
                            return
                        if self.route == '/honeyprint/interactions' and self.command == 'POST':
                            event = read_observation(self)
                            self.record(event['event_type'], event['action'], event['outcome'], event['metadata'])
                            self.finish_response(204, b'', [])
                            return
                        length = self.content_length()
                        ctype = self.headers.get_content_type()
                        upload = ctype in ('multipart/form-data', 'application/octet-stream')
                        limit = adapter.common_settings['upload_max_bytes' if upload else 'request_max_bytes']
                        if length > limit:
                            raise OverflowError()
                        self.request_bytes = length
                        data = BytesIO()
                        self.read_body(length, data)
                    except OverflowError:
                        self.error_response(413, 'Request too large')
                        return
                    except TimeoutError:
                        self.error_response(408, 'Request body timed out')
                        return
                    except (ValueError, RecursionError):
                        self.error_response(400, 'Invalid request')
                        return
                    try:
                        status, body, headers, head_length = self.relay(data.getvalue())
                    except (OSError, ValueError, http.client.HTTPException):
                        self.error_response(502, 'Custom backend request failed')
                        return
                    self.finish_response(status, body, headers, head_length=head_length)

                def relay(self, data):
                    excluded = self.connection_tokens(self.headers.get_all('Connection', []))
                    selected = {key: self.headers[key] for key in self.forwarded_request_headers
                                if key in self.headers and key.lower() not in excluded}
                    with closing(adapter._connection(5)) as connection:
                        connection.request(self.command, adapter._target_path(self.path),
                                           body=data or None, headers=selected)
                        response = connection.getresponse()
                        status = response.status
                        excluded = self.connection_tokens(response.headers.get_all('Connection', []))
                        headers = []
                        for key, value in response.getheaders():
                            lower = key.lower()
                            if lower in excluded:
                                continue
                            if lower in self.forwarded_response_headers or lower.startswith('access-control-'):
                                if lower == 'location':
                                    value = adapter._redirect(value)
                                headers.append((key, value))
                        head_length = response.getheader('Content-Length')
                        if self.command == 'HEAD' or status in (204, 205, 304):
                            return status, b'', headers, head_length
                        body = self.read_upstream(response)
                        if (self.command == 'GET' and status == 200
                                and response.headers.get_content_type() == 'text/html'
                                and response.getheader('Content-Encoding', 'identity').lower() == 'identity'):
                            script = b'<script src="/honeyprint-interactions.js" defer></script>'
                            if not re.search(br'honeyprint-interactions\.js', body, re.I):
                                body, inserted = re.subn(br'</body\s*>', lambda match: script + match.group(),
                                                        body, count=1, flags=re.I)
                                if not inserted:
                                    body += script
                                headers = [(key, value) for key, value in headers
                                           if key.lower() not in ('etag', 'last-modified', 'accept-ranges')]
                        return status, body, headers, None

                @staticmethod
                def connection_tokens(values):
                    return {word.strip().lower() for value in values for word in value.split(',')}

                @staticmethod
                def read_upstream(response):
                    limit = 2097152
                    expected = response.length
                    if expected is not None and expected > limit:
                        raise ValueError()
                    body = bytearray()
                    deadline = time.monotonic() + 10
                    while len(body) <= limit and time.monotonic() < deadline:
                        chunk = response.read1(min(65536, limit + 1 - len(body)))
                        if not chunk:
                            if expected is not None and len(body) != expected:
                                raise ValueError('Incomplete upstream response')
                            return bytes(body)
                        body.extend(chunk)
                    raise ValueError('Upstream response exceeds the proxy limit or deadline')

                def error_response(self, status, message):
                    self.finish_response(status, json.dumps({'error': message}).encode(),
                                         [('Content-Type', 'application/json')])

                def finish_response(self, status, body, headers, *, head_length=None):
                    self.send_response(status)
                    for key, value in headers:
                        self.send_header(key, value)
                    if status != 204:
                        if self.command == 'HEAD' or status == 304:
                            if head_length and head_length.isascii() and head_length.isdigit():
                                self.send_header('Content-Length', head_length)
                        else:
                            self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    if self.command != 'HEAD' and status not in (204, 205, 304):
                        self.wfile.write(body)
                        self.response_bytes = len(body)

            self.server = CustomHTTPServer(('127.0.0.1', self.front_port), Handler)
            deadline=time.monotonic()+30
            while time.monotonic()<deadline:
                if self.health(self)['ready']:return self
                if self.process is not None and self.process.poll() is not None:break
                time.sleep(.1)
            raise AdapterError('Custom code failed its owned HTTP health check; inspect custom.log')
        except Exception:
            self.stop(self);raise
    def health(self,instance):
        if (instance is not self or self.process is None or self.process.poll() is not None or self.failed
                or (self.thread is not None and not self.thread.is_alive())):
            return {'ready':False}
        connection=http.client.HTTPConnection('127.0.0.1',self.backend_port,timeout=2)
        try:
            connection.request('GET',self.health_path);response=connection.getresponse()
            return {'ready':bool(200<=response.status<400 and response.getheader('X-HoneyPrint-Instance')==self.token)}
        except (OSError, http.client.HTTPException):return {'ready':False}
        finally:connection.close()
    def observe(self,instance,sink):
        if instance is not self or self.thread is not None:raise AdapterError('Invalid custom observer handle')
        self.sink=sink
        self.thread=threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.1}, daemon=True)
        self.thread.start()
    def stop(self,instance,*,owned_only=True):
        if instance is not self or not owned_only:raise AdapterError('Custom cleanup requires an owned handle')
        if self.server:
            if self.thread:self.server.shutdown();self.thread.join(15)
            self.server.server_close();self.server=None;self.thread=None
        if self.process:
            # The owned process group also contains workers launched by the custom server.
            try:os.killpg(self.process.pid,signal.SIGTERM)
            except ProcessLookupError:pass
            try:self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid,signal.SIGKILL);self.process.wait(timeout=5)
            if self.log_thread:
                self.log_thread.join(2)
                if self.log_thread.is_alive():
                    try:os.killpg(self.process.pid,signal.SIGKILL)
                    except ProcessLookupError:pass
                    self.log_thread.join(5)
                    if self.log_thread.is_alive():raise AdapterError("Custom workers did not release owned log stream")
            self.process.stdout.close();self.process=None;self.log_thread=None
        self.sink=None
        if self.failed:
            raise AdapterError('Custom bridge evidence was not fully delivered')
    def cleanup_prepared(self,plan):self.stop(self)
