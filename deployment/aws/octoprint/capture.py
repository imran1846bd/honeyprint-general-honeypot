"""Capture on the host and split the unbuffered tcpdump stream by packet time."""
from contextlib import suppress
from datetime import date, datetime, timedelta
import errno
from hashlib import file_digest
import logging
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import struct
import subprocess
from threading import Event
import time
import uuid

from deployment.aws.octoprint.common import (ROOT, UTC, atomic_json, capture_filter, config,
    external_interface, lock, now, output, read_json, require_mount, sync_dir, timestamp, week_for)

# Keep yesterday open briefly to admit packets buffered around the UTC boundary.
LATE_SECONDS = 120
HEARTBEAT_SECONDS = 15
MAX_RECORD = 16 * 1024 * 1024
HEADER_FORMATS = {
    b'\xd4\xc3\xb2\xa1': ('<', 1_000_000),
    b'\xa1\xb2\xc3\xd4': ('>', 1_000_000),
    b'\x4d\x3c\xb2\xa1': ('<', 1_000_000_000),
    b'\xa1\xb2\x3c\x4d': ('>', 1_000_000_000),
}
SEGMENT = re.compile(r'\d{4}-\d{2}-\d{2}_part_[0-9a-f]{32}\.pcap')
STAT = re.compile(r'(\d+) packets? (captured|received by filter|dropped by kernel)')


class Splitter:
    def __init__(self, root, start):
        self.root = root
        self.start = start
        self.header = None
        self.frame = bytearray()
        self.open_files = {}
        self.endian = None
        self.scale = None
        self.snaplen = None

    def open_day(self, day):
        if day not in self.open_files:
            path = self.root / 'active' / (f'{day}_part_{uuid.uuid4().hex}.pcap')
            stream = path.open('xb', buffering=0)
            self.open_files[day] = (path, stream)
            stream.write(self.header)
        return self.open_files[day][1]

    def sort(self, blob, wall):
        self.frame.extend(blob)
        if self.header is None:
            if len(self.frame) < 24:
                return
            self.header = bytes(self.frame[:24])
            del self.frame[:24]
            try:
                self.endian, self.scale = HEADER_FORMATS[self.header[:4]]
            except KeyError:
                raise ValueError('tcpdump did not emit an expected libpcap header') from None
            major, minor = struct.unpack_from(self.endian + 'HH', self.header, 4)
            self.snaplen = struct.unpack_from(self.endian + 'I', self.header, 16)[0]
            if (major, minor) != (2, 4) or not 0 < self.snaplen <= MAX_RECORD:
                raise ValueError('Invalid pcap stream header')

        # Record a successfully opened, packet-free day as an empty pcap.
        self.rotate(wall)
        position = 0
        while len(self.frame) - position >= 16:
            stamp, fraction, captured, original = struct.unpack_from(self.endian + 'IIII', self.frame, position)
            if fraction >= self.scale or captured > min(self.snaplen, original):
                raise ValueError('Invalid pcap record')
            end = position + 16 + captured
            if end > len(self.frame):
                break
            day = datetime.fromtimestamp(stamp, UTC).date()
            if not self.start <= day <= wall.date() + timedelta(days=1):
                raise ValueError('Capture clock is outside the deployment period')
            self.open_day(day).write(self.frame[position:end])
            position = end
        if position:
            del self.frame[:position]

    def rotate(self, wall):
        if self.header is None:
            return
        self.open_day(wall.date())
        oldest = (wall - timedelta(seconds=LATE_SECONDS)).date()
        for day in tuple(self.open_files):
            if day < oldest:
                self.close(day)

    def close(self, day):
        path, stream = self.open_files.pop(day)
        try:
            os.fsync(stream.fileno())
        finally:
            stream.close()
        move_segment(self.root, path)

    def close_all(self):
        for day in tuple(self.open_files):
            self.close(day)


def move_segment(root, path):
    target = root / 'segments' / path.name
    try:
        os.link(path, target)
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        # systemd can mount the two writable directories separately.
        # Publish only after the complete copy is durable on the destination.
        partial = target.with_name(f'.{target.name}.copying')
        partial.unlink(missing_ok=True)
        try:
            with path.open('rb') as source, partial.open('xb') as destination:
                shutil.copyfileobj(source, destination, 1024 * 1024)
                os.fchmod(destination.fileno(), os.fstat(source.fileno()).st_mode & 0o777)
                destination.flush()
                os.fsync(destination.fileno())
            os.link(partial, target)
        finally:
            partial.unlink(missing_ok=True)
    sync_dir(target.parent)
    path.unlink()
    sync_dir(path.parent)


def recover_active(root):
    # The systemd cgroup kills the old tcpdump before releasing this writer lock.
    for path in sorted((root / 'active').iterdir()):
        if SEGMENT.fullmatch(path.name) and path.is_file() and not path.is_symlink():
            target = root / 'segments' / path.name
            if target.exists():
                if target.is_symlink() or not target.is_file():
                    raise FileExistsError(f'Unexpected capture segment: {target}')
                if not os.path.samefile(path, target):
                    with path.open('rb') as source, target.open('rb') as published:
                        if file_digest(source, 'sha256').digest() != file_digest(published, 'sha256').digest():
                            raise FileExistsError(f'Conflicting capture segment: {target}')
                target.with_name(f'.{target.name}.copying').unlink(missing_ok=True)
                sync_dir(target.parent)
                path.unlink()
                sync_dir(path.parent)
            else:
                move_segment(root, path)


def disk(root, thresholds):
    usage = os.statvfs(root)
    total = usage.f_blocks * usage.f_frsize
    free = usage.f_bavail * usage.f_frsize
    percent = round((total - free) * 100 / total, 2)
    level = 'normal'
    for key, name in [('warning_percent', 'warning'), ('elevated_warning_percent', 'elevated'),
                      ('critical_percent', 'critical')]:
        if percent >= thresholds[key]:
            level = name
    return {'total_bytes': total, 'available_bytes': free, 'used_percent': percent, 'level': level}


def publish_status(root, data):
    atomic_json(root / 'state' / 'collector.json', data)


def collect(root, cfg, identity, interface, bpf, stop, *, command=None, ready=None):
    start = date.fromisoformat(identity['start_date'])
    capture_cfg = cfg['capture']
    session = uuid.uuid4().hex
    journal = root / 'collector_logs' / f'{session}.json'
    args = ['stdbuf', '-o0', 'tcpdump', '-Z', 'hp-capture', '-i', interface, '-p', '-nn',
            '-s', str(capture_cfg['snaplen']), '-B', str(capture_cfg['buffer_kib']),
            '-U', '-w', '-', bpf]
    if command is not None:
        args = command
    state = {'session': session, 'collector_pid': os.getpid(), 'started_at': timestamp(), 'interface': interface,
             'mode': capture_cfg['mode'], 'filter': bpf, 'ports': capture_cfg['monitored_ports'],
             'tcpdump_version': output('tcpdump', '--version').splitlines()[0],
             'packets_captured': None, 'packets_received_by_filter': None,
             'packets_dropped_by_kernel': None, 'status': 'starting'}
    splitter = Splitter(root, start)
    reason = 'capture_failure'
    stderr = b''
    proc = None

    def publish():
        usage = disk(root, cfg['storage'])
        if usage['level'] != state.get('storage', {}).get('level') and usage['level'] != 'normal':
            logging.warning('Evidence volume %s at %s%% used', usage['level'], usage['used_percent'])
        state.update(updated_at=timestamp(), week=week_for(now().date(), start),
                     current_files=[path.name for path, _ in splitter.open_files.values()],
                     storage=usage)
        atomic_json(journal, state)
        publish_status(root, state)

    try:
        publish()
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ, 'pcap')
            selector.register(proc.stderr, selectors.EVENT_READ, 'stderr')
            heartbeat = 0
            deadline = None
            while selector.get_map():
                wall = now()
                monotonic = time.monotonic()
                if deadline is None and (stop.is_set() or disk(root, cfg['storage'])['level'] == 'critical'):
                    reason = 'requested_stop' if stop.is_set() else 'critical_disk'
                    deadline = monotonic + 8
                    with suppress(ProcessLookupError):
                        proc.send_signal(signal.SIGINT)
                if deadline is not None and monotonic > deadline and proc.poll() is None:
                    proc.kill()
                for key, _ in selector.select(timeout=0.5):
                    data = os.read(key.fd, 262144)
                    if not data:
                        selector.unregister(key.fileobj)
                    elif key.data == 'pcap':
                        splitter.sort(data, wall)
                        if splitter.header:
                            if state['status'] != 'running':
                                state['ready_at'] = timestamp()
                                heartbeat = 0
                            state['status'] = 'running'
                    else:
                        stderr += data
                        lines = stderr.split(b'\n')
                        stderr = lines.pop()
                        for raw in lines:
                            line = raw.decode(errors='replace').strip()
                            for count, label in STAT.findall(line):
                                state['packets_' + label.replace(' ', '_')] = int(count)
                            if ready is not None and line.startswith('tcpdump: listening on '):
                                state.update(status='running', ready_at=timestamp())
                                heartbeat = 0
                                ready.set()
                            if line:
                                logging.info('tcpdump: %s', line[:800])
                splitter.rotate(wall)
                if monotonic >= heartbeat:
                    publish()
                    if command is None and proc.poll() is None and deadline is None and state['status'] == 'running':
                        with suppress(ProcessLookupError):
                            proc.send_signal(signal.SIGUSR1)
                    heartbeat = monotonic + HEARTBEAT_SECONDS
        status = proc.wait(timeout=10)
        if command is not None and stop.is_set() and status in (0, -signal.SIGHUP, -signal.SIGINT, 129, 130):
            reason = 'requested_stop'
            status = 0
        if status != 0 or reason == 'capture_failure' or splitter.frame:
            raise RuntimeError(f'tcpdump ended unexpectedly (status {proc.returncode}; '
                               f'{len(splitter.frame)} pending stream bytes)')
        return reason
    finally:
        if proc is not None:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            proc.stdout.close()
            proc.stderr.close()
        try:
            splitter.close_all()
        finally:
            state.update(stopped_at=timestamp(), stop_reason=reason,
                         status={'requested_stop': 'stopped', 'critical_disk': 'degraded'}.get(reason, 'failed'))
            publish()


def main():
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    require_mount()
    cfg = config()
    identity = read_json(ROOT / 'deployment.json')
    if not identity:
        raise RuntimeError('Missing deployment identity')
    interface = external_interface(cfg['capture']['interface'])
    bpf = capture_filter(cfg['capture'])
    output('tcpdump', '-i', interface, '-d', bpf)
    stop = Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    with lock(ROOT / 'state' / 'writer.lock', wait=False):
        recover_active(ROOT)
        while not stop.is_set():
            usage = disk(ROOT, cfg['storage'])
            if usage['level'] == 'critical':
                previous = read_json(ROOT / 'state' / 'collector.json', {})
                gap_start = previous.get('gap_started_at') or previous.get('stopped_at') or timestamp()
                publish_status(ROOT, {**previous, 'status': 'degraded', 'stop_reason': 'critical_disk',
                                      'gap_started_at': gap_start, 'updated_at': timestamp(), 'storage': usage,
                                      'interface': interface, 'mode': cfg['capture']['mode'],
                                      'filter': bpf, 'current_files': []})
                logging.warning('Capture paused for storage protection (%s%% used)', usage['used_percent'])
                stop.wait(30)
                continue
            logging.info('Starting packet capture on %s with %s', interface, bpf)
            collect(ROOT, cfg, identity, interface, bpf, stop)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
