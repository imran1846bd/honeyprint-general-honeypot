"""Capture local Klipper traffic on macOS alongside the foreground launcher."""
from concurrent.futures import Future
from functools import partial
import heapq
import os
from pathlib import Path
import shutil
import struct
import subprocess
from threading import Event, Thread
import time

from deployment.aws.klipper.capture import HEADER_FORMATS, collect, recover_active
from deployment.aws.klipper.common import DIRECTORIES, config, initialize, lock
from deployment.aws.klipper.evidence import final_day, inspect_pcap, maintain

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_EVIDENCE = Path.home() / 'Desktop' / 'HoneyPrintEvidence' / 'klipper'


def packet_records(path, expected):
    with path.open('rb') as stream:
        header = stream.read(24)
        if header != expected:
            raise ValueError('Local PCAP segments have incompatible capture headers')
        endian, _ = HEADER_FORMATS[header[:4]]
        while record := stream.read(16):
            second, fraction, size, _ = struct.unpack(endian + 'IIII', record)
            yield (second, fraction), record + stream.read(size)


def merge_segments(destination, segments):
    with segments[0][0].open('rb') as source:
        header = source.read(24)
    with destination.open('wb') as stream:
        stream.write(header)
        for _, packet in heapq.merge(*(packet_records(path, header) for path, _ in segments),
                                     key=lambda item: item[0]):
            stream.write(packet)


def finalize_local(root, cfg):
    maintain(root, cfg, finalize=partial(final_day, inspect=inspect_pcap, merge=merge_segments, analyze=None))


def maintenance():
    cfg = config(ROOT / 'deployment/aws/klipper/config.example.json')
    cfg['capture']['monitored_ports'] = [int(port) for port in os.environ['HONEYPRINT_PCAP_PORTS'].split(',')]
    evidence = Path(os.environ['HONEYPRINT_LOCAL_PCAP_DIR'])
    with lock(evidence / 'state' / 'maintenance.lock'):
        finalize_local(evidence, cfg)


class LocalCapture:
    def __init__(self, port, stopping, directory=None, *, extra_ports=()):
        self.evidence = directory or DEFAULT_EVIDENCE
        self.stop = stopping
        self.ready = Event()
        self.result = Future()
        self.job = None
        self.interval = 0
        self.ports = (port, *extra_ports)
        self.cfg = config(ROOT / 'deployment/aws/klipper/config.example.json')
        self.cfg['capture']['monitored_ports'] = list(self.ports)
        self.thread = Thread(target=self.record, name='local-klipper-pcap')

    def record(self):
        try:
            with lock(self.evidence / 'state' / 'writer.lock', wait=False):
                identity = initialize(self.evidence, self.cfg)
                recover_active(self.evidence)
                bpf = ' or '.join(f'tcp port {port}' for port in self.ports)
                command = ['/usr/bin/sudo', '-n', '/usr/sbin/tcpdump', '-i', 'lo0', '-p',
                           '-nn', '-s', '0', '--immediate-mode', '-U', '-w', '-', bpf]
                result = collect(self.evidence, self.cfg, identity, 'lo0', bpf, self.stop,
                                 command=command, ready=self.ready)
                self.result.set_result(result)
        except Exception as error:
            self.result.set_exception(error)

    def start(self):
        self.evidence.mkdir(parents=True, exist_ok=True, mode=0o700)
        for directory in DIRECTORIES:
            (self.evidence / directory).mkdir(exist_ok=True, mode=0o700)
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.ready.wait(0.1):
            self.check()
            if time.monotonic() >= deadline:
                raise RuntimeError('Local tcpdump did not become ready')
        print(f'Local PCAP evidence: {self.evidence}', flush=True)
        self.tick()

    def check(self):
        if self.result.done():
            reason = self.result.result()
            if not self.stop.is_set():
                raise RuntimeError(f'Local packet capture stopped: {reason}')

    def tick(self):
        self.check()
        if self.job is not None and self.job.poll() is not None:
            if self.job.returncode:
                print('PCAP maintenance failed. Closed capture segments remain available.', flush=True)
            self.job = None
        if self.job is None and time.monotonic() >= self.interval:
            import sys
            self.job = subprocess.Popen([sys.executable, '-m', 'deployment.local_pcap'],
                                        cwd=ROOT, env=dict(os.environ, HONEYPRINT_PCAP_PORTS=','.join(map(str, self.ports)),
                                                           HONEYPRINT_LOCAL_PCAP_DIR=str(self.evidence)),
                                        start_new_session=True)
            self.interval = time.monotonic() + 60

    def close(self):
        self.stop.set()
        if self.thread.ident is not None:
            self.thread.join()
        if self.job is not None and self.job.poll() is None:
            self.job.terminate()
            self.job.wait(timeout=10)


if __name__ == '__main__':
    maintenance()
