"""Serve the General interaction dashboard and cached network evidence."""
from datetime import datetime, timedelta
from html import escape
from contextlib import suppress
import os
from pathlib import Path
import re
import shutil
from urllib.parse import urlsplit

from dashboard.server import create_server
from deployment.aws.octoprint.capture import disk
from deployment.aws.octoprint.common import ROOT, config, dashboard_public_ip, now, read_json, require_mount
from deployment.aws.octoprint.evidence import DAY, WEEK

HOST = re.compile(r'(localhost|127\.0\.0\.1|\[::1\])(?::[1-9][0-9]{0,4})?')
STYLE = """
body{margin:0;background:#101827;color:#e5ecf6;font:16px system-ui}
main{max-width:1080px;margin:2rem auto;padding:0 1rem}
a{color:#8accff} label{display:block;margin:1rem 0}
input{background:#161f2f;color:inherit;padding:.6rem;border:1px solid #597087;border-radius:4px}
button{background:#8accff;color:#101827;border:0;padding:.6rem 1rem;border-radius:4px;cursor:pointer}
table{width:100%;border-collapse:collapse;margin:1rem 0}td,th{text-align:left;border-bottom:1px solid #586477;padding:.35rem}
small{color:#becbd9} code{overflow-wrap:anywhere} nav{display:flex;gap:1rem;margin-bottom:1rem}
"""


def page(title, body):
    return (f'<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            f'<title>{escape(title)}</title><style>{STYLE}</style><main><h1>{escape(title)}</h1>{body}</main></html>')


def text(value):
    return 'Unavailable' if value is None else escape(str(value))


def table(headers, rows):
    return ('<table><thead><tr>' + ''.join(f'<th>{escape(col)}</th>' for col in headers)
            + '</tr></thead><tbody>' + ''.join('<tr>' + ''.join(f'<td>{col}</td>' for col in row) + '</tr>'
                                             for row in rows) + '</tbody></table>')


class Monitor:
    def __init__(self, root, cfg):
        self.root = root
        self.config = cfg

    @staticmethod
    def navigation(session):
        return '<nav><a href="/">Interactions</a><a href="/network">Network evidence</a></nav>'

    @staticmethod
    def send(handler, status, body='', *, cookie=None, location=None):
        payload = body.encode()
        handler.send_response(status)
        handler.send_header('Content-Type', 'text/html; charset=utf-8')
        handler.send_header('Content-Length', str(len(payload)))
        handler.send_header('Cache-Control', 'no-store')
        handler.send_header('X-Content-Type-Options', 'nosniff')
        handler.send_header('Referrer-Policy', 'same-origin')
        handler.send_header('Content-Security-Policy', "default-src 'none'; style-src 'unsafe-inline'; "
                            "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
        if cookie:
            handler.send_header('Set-Cookie', cookie)
        if location:
            handler.send_header('Location', location)
        if status == 429:
            handler.send_header('Retry-After', '300')
        handler.end_headers()
        if payload:
            handler.wfile.write(payload)

    def handle(self, handler, method):
        host = handler.headers.get('Host', '')
        route = urlsplit(handler.path)
        public_ip = dashboard_public_ip()
        valid_host = HOST.fullmatch(host) or (public_ip and host == f'{public_ip}:8090')
        if not valid_host or route.netloc or route.scheme or len(handler.path) > 2048:
            self.send(handler, 400, 'Invalid dashboard request')
            return True
        handler.monitor_session = None
        if method == 'POST' and (handler.headers.get('Origin') not in (None, 'null', f'http://{host}')
                                 or handler.headers.get('Sec-Fetch-Site') == 'cross-site'):
            self.send(handler, 403, 'Cross-origin request refused')
            return True
        path = route.path
        if method == 'GET' and path in ('/login', '/settings', '/logout'):
            self.send(handler, 303, location='/')
        elif method == 'GET' and path in ('/network', '/api/network'):
            data = self.summary()
            if path == '/api/network':
                handler.respond(200, data)
            else:
                self.send(handler, 200, self.network_page(None, data))
        elif method == 'GET' and path.startswith('/api/network/download/'):
            self.download(handler, path.removeprefix('/api/network/download/'))
        else:
            return False
        return True

    def summary(self):
        cache = read_json(self.root / 'state' / 'network.json', {})
        collector = read_json(self.root / 'state' / 'collector.json', {})
        if collector.get('status') in ('running', 'starting'):
            age = now() - datetime.fromisoformat(collector['updated_at'])
            if age > timedelta(seconds=70):
                collector['status'] = 'failed'
            else:
                collector['uptime_seconds'] = int((now() - datetime.fromisoformat(collector['started_at'])).total_seconds())
        metadata = read_json(self.root / 'deployment.json', {})
        app_bytes = 0
        for name in ('events.sqlite3', 'analysis.sqlite3'):
            for suffix in ('', '-wal', '-shm', '-journal'):
                with suppress(FileNotFoundError):
                    app_bytes += (self.root / 'interaction_logs' / (name + suffix)).lstat().st_size
        return {**cache, 'collector': collector, 'deployment': metadata,
                'storage': disk(self.root, self.config['storage']),
                'category_bytes': {**cache.get('category_bytes', {}), 'interaction_sqlite': app_bytes}}

    def network_page(self, session, data):
        collector = data['collector']
        totals = data.get('totals', {})
        details = [('Status', collector.get('status', 'Awaiting capture')),
                   ('Interface', collector.get('interface')), ('Mode', collector.get('mode')),
                   ('Research week', collector.get('week', data.get('current_week'))),
                   ('Active files', ', '.join(collector.get('current_files', []))),
                   ('Updated (UTC)', collector.get('updated_at')),
                   ('Uptime (seconds)', collector.get('uptime_seconds')),
                   ('Kernel drops (current capture process)', collector.get('packets_dropped_by_kernel')),
                   ('Latest backup (UTC)', data.get('last_successful_backup')),
                   ('Evidence volume used (%)', data['storage']['used_percent']),
                   ('Disk status', data['storage']['level'])]
        summary = [('Packets in finalized PCAPs', totals.get('captured_packets')),
                   ('Captured bytes in finalized PCAPs', totals.get('captured_bytes')),
                   ('Unique observed sources (minimum if capped)', totals.get('unique_sources')),
                   ('TCP SYN packets without ACK', totals.get('syn_without_ack')),
                   ('Sum of per-day decoded TCP streams', totals.get('tcp_streams_by_day_total'))]
        daily = []
        for day in data.get('daily', []):
            name = day.get('file', '')
            if DAY.fullmatch(name):
                label = f'<a href="/api/network/download/daily/{name}">{escape(name)}</a>'
                digest = f'<code>{text(day["sha256"])}</code>'
            else:
                label, digest = 'Missing or invalid', 'Unavailable'
            daily.append((text(day['date']), label, text(day.get('packets')), text(day.get('bytes_on_disk')), digest,
                          text(len(day.get('invalid_segments', [])) + len(day.get('late_segments', [])))))
        weeks = []
        for week in data.get('weeks', []):
            name = f'octoprint_week_{week["week"]}'
            label = (f'<a href="/api/network/download/archive/{name}.tar.gz">{name}</a>'
                     if week['has_local_archive'] else name)
            weeks.append((label, text(week['bytes']), text(week['upload_status']),
                          text(', '.join(week.get('missing_dates') or []) or 'None recorded'),
                          f'<code>{text(week["sha256"])}</code>'))
        gaps = [(text(g.get('from')), text(g.get('until')), text(g.get('reason'))) for g in data.get('known_gaps', [])]
        usage = [(text(key.replace('_', ' ').capitalize()), text(size)) for key, size in data['category_bytes'].items()]
        body = (self.navigation(session) + '<h2>Collector</h2>' + table(['Property', 'Value'], [(n, text(v)) for n, v in details])
                + '<h2>Evidence volume breakdown</h2>' + table(['Category', 'Logical bytes'], usage)
                + '<h2>Finalized statistics</h2>' + table(['Measurement', 'Value'], [(n, text(v)) for n, v in summary])
                + '<h3>Destination ports</h3>' + table(['Port', 'Packets'], [tuple(map(text, x)) for x in totals.get('destination_port_packets', [])])
                + '<h3>Decoded protocols</h3>' + table(['Protocol', 'Packets'], [tuple(map(text, x)) for x in totals.get('protocol_packets', [])])
                + '<h2>Observed collection gaps this week</h2>' + table(['From UTC', 'Until UTC', 'Reason'], gaps)
                + '<h2>Daily captures</h2>' + table(['UTC date', 'PCAP', 'Packets', 'Size in bytes', 'Finalized SHA-256', 'Invalid or late segments'], daily)
                + '<h2>Weekly archives</h2>' + table(['Archive', 'Size in bytes', 'S3 status', 'Missing dates', 'Archive SHA-256'], weeks))
        return page('Network evidence', body)

    def download(self, handler, part):
        category, _, name = part.partition('/')
        path = None
        if category == 'daily' and DAY.fullmatch(name):
            from datetime import date
            from deployment.aws.octoprint.common import week_for
            try:
                day = date.fromisoformat(name[:-5])
                identity = read_json(self.root / 'deployment.json')
                week = week_for(day, date.fromisoformat(identity['start_date']))
                if (read_json(self.root / 'analysis' / f'{day}.json', {}).get('file') == name):
                    path = self.root / 'pcap' / f'octoprint_week_{week}' / name
            except ValueError:
                pass
        elif category == 'archive' and name.endswith('.tar.gz') and WEEK.fullmatch(name[:-7]):
            if read_json(self.root / 'upload_state' / f'{name[:-7]}.json', {}).get('archive') == name:
                path = self.root / 'archives' / name
        if path is None or path.resolve() != path or not path.is_file():
            handler.respond(404, {'error': 'finalized evidence not found'})
            return
        with path.open('rb') as stream:
            handler.send_response(200)
            handler.send_header('Content-Type', 'application/octet-stream')
            handler.send_header('Content-Disposition', f'attachment; filename="{name}"')
            handler.send_header('Content-Length', str(os.fstat(stream.fileno()).st_size))
            handler.send_header('Cache-Control', 'no-store')
            handler.send_header('X-Content-Type-Options', 'nosniff')
            handler.end_headers()
            shutil.copyfileobj(stream, handler.wfile, 1024 * 1024)


def main():
    require_mount()
    runtime = ROOT / 'interaction_logs'
    with create_server(runtime / 'events.sqlite3', alerts=runtime / 'analysis.sqlite3',
                       predictions=runtime / 'analysis.sqlite3',
                       access=Monitor(ROOT, config()),
                       host='0.0.0.0' if dashboard_public_ip() else '127.0.0.1') as server:
        server.serve_forever()


if __name__ == '__main__':
    main()
