"""Finalize closed captures, verify weekly archives, and publish cached summaries."""
from collections import Counter
from contextlib import contextmanager
from datetime import date, datetime, time as clock_time, timedelta
import gzip
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import time
import subprocess
import tarfile
import tempfile
from threading import Timer

from deployment.aws.octoprint.capture import HEADER_FORMATS, SEGMENT, disk
from deployment.aws.octoprint.common import (ROOT, UTC, atomic_json, capture_filter, config, lock, now,
    read_json, require_mount, run, sync_dir, timestamp, week_dates, week_for)

WEEK = re.compile(r'octoprint_week_([1-9][0-9]*)')
DAY = re.compile(r'\d{4}-\d{2}-\d{2}\.pcap')
CLOSED_DELAY = timedelta(minutes=5)
MAX_IPS = 100_000
MAX_TCP_STREAMS = 100_000
HASH_BLOCK = 1024 * 1024


def hash_stream(stream):
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(HASH_BLOCK), b''):
        digest.update(block)
    return digest.hexdigest()


def sha256(path):
    with path.open('rb') as stream:
        return hash_stream(stream)


@contextmanager
def temporary_file(directory):
    fd, path = tempfile.mkstemp(dir=directory, prefix='.incomplete-')
    os.fchmod(fd, 0o640)
    os.close(fd)
    try:
        yield Path(path)
    finally:
        Path(path).unlink(missing_ok=True)


def publish_file(temporary, destination):
    with temporary.open('rb') as stream:
        os.fsync(stream.fileno())
    os.link(temporary, destination)  # never overwrite finalized evidence
    sync_dir(destination.parent)


def inspect_pcap(path):
    packets, byte_count = 0, 0
    first = last = None
    size = path.stat().st_size
    with path.open('rb') as stream:
        header = stream.read(24)
        if len(header) != 24 or header[:4] not in HEADER_FORMATS:
            raise ValueError('Invalid PCAP header')
        endian, scale = HEADER_FORMATS[header[:4]]
        major, minor, _, _, snaplen, _ = struct.unpack(endian + 'HHIIII', header[4:])
        if (major, minor) != (2, 4) or not snaplen:
            raise ValueError('Unsupported PCAP version or snapshot length')
        while stream.tell() < size:
            record = stream.read(16)
            if len(record) != 16:
                raise ValueError('Truncated PCAP record header')
            seconds, fraction, captured, original = struct.unpack(endian + 'IIII', record)
            if fraction >= scale or captured > min(snaplen, original) or stream.tell() + captured > size:
                raise ValueError('Invalid or truncated PCAP payload')
            stamp = seconds + fraction / scale
            first = stamp if first is None else min(first, stamp)
            last = stamp if last is None else max(last, stamp)
            packets += 1
            byte_count += captured
            stream.seek(captured, os.SEEK_CUR)
    stamp_string = lambda value: datetime.fromtimestamp(value, UTC).isoformat() if value is not None else None
    return {'file': path.name, 'bytes_on_disk': size, 'packets': packets, 'captured_bytes': byte_count,
            'first_packet_at': stamp_string(first), 'last_packet_at': stamp_string(last)}


def checked_pcap(path):
    info = inspect_pcap(path)
    run('capinfos', '-c', str(path), timeout=600, stdout=subprocess.DEVNULL)
    return info


def statistics(path, deployment_id):
    sources, streams = set(), set()
    protocols, ports = Counter(), Counter()
    attempts = 0
    ips_truncated = streams_truncated = False
    fields = ('ip.src', 'ipv6.src', 'tcp.dstport', 'udp.dstport', 'tcp.flags.syn',
              'tcp.flags.ack', 'tcp.stream', '_ws.col.Protocol')
    command = ['tshark', '-n', '-l', '-r', str(path), '-T', 'fields',
               '-E', 'separator=/t', '-E', 'occurrence=f']
    for field in fields:
        command.extend(('-e', field))
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True, encoding='utf-8', errors='replace') as process:
        timer = Timer(600, process.kill)
        timer.start()
        try:
            for line in process.stdout:
                values = line.rstrip('\r\n').split('\t')
                if len(values) != len(fields):
                    continue
                ipv4, ipv6, tcp, udp, syn, ack, stream, protocol = values
                if address := ipv4 or ipv6:
                    key = hashlib.sha256(f'{deployment_id}/{address}'.encode()).hexdigest()
                    if len(sources) < MAX_IPS:
                        sources.add(key)
                    elif key not in sources:
                        ips_truncated = True
                if port := tcp or udp:
                    if port.isascii() and port.isdecimal() and len(port) <= 5:
                        ports[('tcp/' if tcp else 'udp/') + port] += 1
                if re.fullmatch(r'[a-zA-Z0-9_.+/-]{1,40}', protocol):
                    protocols[protocol] += 1
                if syn in ('1', 'True') and ack in ('0', 'False'):
                    attempts += 1
                if stream.isascii() and stream.isdecimal():
                    if len(streams) < MAX_TCP_STREAMS:
                        streams.add(stream)
                    elif stream not in streams:
                        streams_truncated = True
            if process.wait() != 0:
                raise RuntimeError('TShark decoding failed or exceeded its time budget')
        finally:
            timer.cancel()
    return {'source_hashes': sorted(sources), 'sources_truncated': ips_truncated,
            'tcp_streams': len(streams), 'tcp_streams_truncated': streams_truncated,
            'syn_without_ack': attempts, 'protocol_packets': dict(protocols), 'destination_port_packets': dict(ports)}


def eligible(day, wall):
    return wall >= datetime.combine(day + timedelta(days=1), clock_time(), UTC) + CLOSED_DELAY


def final_day(root, day, start, deployment_id, *, inspect=checked_pcap, merge=None, analyze=statistics):
    tag = day.isoformat()
    result = root / 'pcap' / f'octoprint_week_{week_for(day, start)}'
    result.mkdir(exist_ok=True)
    destination = result / f'{tag}.pcap'
    cache = root / 'analysis' / f'{tag}.json'
    if any((root / 'active').glob(f'{tag}_part_*.pcap')):
        return
    segments = [p for p in sorted((root / 'segments').glob(f'{tag}_part_*.pcap'))
                if SEGMENT.fullmatch(p.name) and not p.is_symlink()]
    previous = read_json(cache, {})
    if previous and (previous.get('local_pruned') or destination.exists()):
        if excess := [p.name for p in segments if p.name not in previous['segments']]:
            if previous.get('late_segments') != excess:
                previous['late_segments'] = excess
                atomic_json(cache, previous)
        return

    bad, good = [], []
    for segment in segments:
        try:
            good.append((segment, inspect(segment)))
        except (ValueError, subprocess.CalledProcessError):
            bad.append(segment.name)
    record = {'date': tag, 'segments': [path.name for path in segments], 'invalid_segments': bad}
    if len(good) > 1 and not destination.exists():
        if shutil.disk_usage(root).free < sum(info['bytes_on_disk'] for _, info in good) + 8 * HASH_BLOCK:
            raise OSError(f'Insufficient disk space to merge {tag}')
        with temporary_file(result) as temp:
            if merge is None:
                run('mergecap', '-F', 'pcap', '-w', str(temp), *(str(path) for path, _ in good), timeout=1800)
            else:
                merge(temp, good)
            merged = inspect(temp)
            if any(merged[field] != sum(info[field] for _, info in good) for field in ('packets', 'captured_bytes')):
                raise RuntimeError(f'Merged PCAP totals differ from source segments for {tag}')
            publish_file(temp, destination)
    elif len(good) == 1 and not destination.exists():
        publish_file(good[0][0], destination)
    if destination.exists():
        record.update(inspect(destination), sha256=sha256(destination))
        try:
            record['statistics'] = analyze(destination, deployment_id) if analyze else None
        except (RuntimeError, OSError) as error:
            record['statistics'] = None
            logging.warning('Protocol analysis unavailable for %s: %s', tag, error)
    elif bad:
        record['failed'] = True
    else:
        return
    atomic_json(cache, record)


def collector_history(root):
    return sorted((read_json(path) for path in (root / 'collector_logs').glob('*.json')),
                  key=lambda row: row['started_at'])


def coverage(period, history, *, until=None):
    begin = datetime.combine(period[0], clock_time(), UTC)
    end = datetime.combine(period[-1] + timedelta(days=1), clock_time(), UTC)
    if until:
        end = min(until, end)
    cursor = begin
    sessions, gaps = [], []
    for row in history:
        started = datetime.fromisoformat(row['started_at'])
        stopped = datetime.fromisoformat(row.get('stopped_at', row['updated_at']))
        if started >= end or stopped <= begin:
            continue
        sessions.append({key: value for key, value in row.items() if key not in ('storage', 'current_files')})
        if not row.get('ready_at'):
            continue
        ready = max(begin, datetime.fromisoformat(row['ready_at']))
        ready = min(end, ready)
        if ready > cursor:
            gaps.append({'from': cursor.isoformat(), 'until': ready.isoformat(), 'reason': 'capture not recorded'})
        cursor = max(cursor, min(end, stopped))
    if cursor < end:
        gaps.append({'from': cursor.isoformat(), 'until': end.isoformat(), 'reason': 'capture not recorded'})
    return sessions, gaps


def verify_archive(path, folder, expected):
    with gzip.open(path, 'rb') as compressed, tarfile.open(fileobj=compressed, mode='r|') as archive:
        seen = set()
        for member in archive:
            if not member.isfile() or member.name not in expected or member.name in seen:
                raise RuntimeError('Unexpected file in weekly archive')
            with archive.extractfile(member) as stream:
                if hash_stream(stream) != expected[member.name]:
                    raise RuntimeError('Weekly archive member checksum mismatch')
            seen.add(member.name)
        if seen != set(expected) or not all(name.startswith(folder + '/') for name in seen):
            raise RuntimeError('Weekly archive is missing evidence')
        # Consume the gzip trailer to validate the compressed stream as well.
        while compressed.read(HASH_BLOCK):
            pass


def weekly_archive(root, week, days, identity, cfg, history):
    folder = f'octoprint_week_{week}'
    source = root / 'pcap' / folder
    destination = root / 'archives' / f'{folder}.tar.gz'
    manifest = root / 'upload_state' / f'{folder}.json'
    if destination.exists() and manifest.exists():
        return
    if not destination.exists() and manifest.exists():
        if read_json(manifest).get('local_pruned'):
            return
        raise RuntimeError(f'Archive missing for {folder}')
    source.mkdir(exist_ok=True)
    records = [read_json(root / 'analysis' / f'{day.isoformat()}.json', {'date': day.isoformat()}) for day in days]
    if any(list((root / 'active').glob(f'{day.isoformat()}_part_*.pcap')) for day in days):
        return
    specs = {entry['file']: entry['sha256'] for entry in records if 'file' in entry}
    invalid = {r['date']: r['invalid_segments'] for r in records if r.get('invalid_segments')}
    expected_names = {f'{d.isoformat()}.pcap' for d in days}
    if set(specs) - expected_names or {p.name for p in source.glob('*.pcap')} != set(specs):
        raise RuntimeError(f'Unexpected or unfinalized PCAP in {folder}')
    if not destination.exists():
        original_bytes = sum((source / name).stat().st_size for name in specs)
        usage = shutil.disk_usage(root)
        reserved = usage.total * (100 - cfg['storage']['critical_percent']) // 100
        if usage.free < original_bytes + max(8 * HASH_BLOCK, original_bytes // 100) + reserved:
            raise OSError(f'Insufficient disk space to archive {folder} while preserving the capture reserve')
        for name, digest in specs.items():
            if sha256(source / name) != digest:
                raise RuntimeError(f'Local checksum mismatch for {name}')
        with (source / 'SHA256SUMS.txt').open('w', encoding='ascii') as sums:
            sums.writelines(f'{digest}  {name}\n' for name, digest in sorted(specs.items()))
            sums.flush()
            os.fsync(sums.fileno())
        sessions, gaps = coverage(days, history)
        meta = {**identity, 'region': cfg['s3']['region'], 'week': week, 'week_start_date': str(days[0]),
                'week_end_date': str(days[-1]), 'missing_dates': [r['date'] for r in records if 'file' not in r],
                'capture_sessions': sessions, 'known_gaps': gaps, 'invalid_segments': invalid,
                'capture_configuration': {'mode': cfg['capture']['mode'],
                    'configured_interface': cfg['capture']['interface'],
                    'filter': capture_filter(cfg['capture']), 'ports': cfg['capture']['monitored_ports']},
                'late_segments': {r['date']: r['late_segments'] for r in records if r.get('late_segments')},
                'reported_kernel_drops': (sum(row['packets_dropped_by_kernel'] for row in sessions
                                              if row.get('packets_dropped_by_kernel') is not None)
                                          if any(row.get('packets_dropped_by_kernel') is not None for row in sessions) else None),
                'daily_files': [{key: value for key, value in r.items() if key not in ('statistics', 'segments')}
                                for r in records if 'file' in r], 'archive_created_at': timestamp()}
        atomic_json(source / 'metadata.json', meta)
    else:
        meta = read_json(source / 'metadata.json')
    expected = {f'{folder}/{name}': digest for name, digest in specs.items()}
    expected.update({f'{folder}/{name}': sha256(source / name) for name in ('metadata.json', 'SHA256SUMS.txt')})
    if not destination.exists():
        with temporary_file(destination.parent) as temp:
            with tarfile.open(temp, 'w:gz', compresslevel=3) as archive:
                for name in sorted(expected):
                    archive.add(source / Path(name).name, arcname=name, recursive=False)
            verify_archive(temp, folder, expected)
            publish_file(temp, destination)
    else:
        verify_archive(destination, folder, expected)
    atomic_json(manifest, {'week': week, 'archive': destination.name, 'created_at': meta['archive_created_at'],
                           'sha256': sha256(destination), 'bytes': destination.stat().st_size,
                           'upload_status': 'pending' if cfg['s3']['bucket'] else 'disabled'})


def category_usage(root):
    """Collect logical category sizes off-request. The volume total remains authoritative."""
    mapping = {'active': 'active_pcaps', 'segments': 'closed_segments', 'pcap': 'finalized_pcaps',
               'archives': 'weekly_archives', 'collector_logs': 'collector_logs', 'analysis': 'analysis_cache'}
    result = Counter()
    for directory, category in mapping.items():
        result[category] = 0
        for parent, _, files in os.walk(root / directory, followlinks=False):
            for name in files:
                path = Path(parent) / name
                try:
                    status = path.lstat()
                except FileNotFoundError:
                    continue  # active segments can move during the snapshot
                if stat.S_ISREG(status.st_mode):
                    key = 'temporary_outputs' if name.startswith('.incomplete-') else category
                    result[key] += status.st_size
    return dict(result)


def publish_summary(root, cfg, identity, today, current_time, history):
    aggregate_ips = set()
    protocols, ports = Counter(), Counter()
    days = []
    sources_truncated = False
    counts_available = 0
    totals = Counter()
    for path in sorted((root / 'analysis').glob('????-??-??.json')):
        entry = read_json(path)
        if stats := entry.get('statistics'):
            counts_available += 1
            for key in stats['source_hashes']:
                if len(aggregate_ips) < MAX_IPS:
                    aggregate_ips.add(key)
                elif key not in aggregate_ips:
                    sources_truncated = True
            sources_truncated |= stats['sources_truncated']
            ports.update(stats['destination_port_packets'])
            protocols.update(stats['protocol_packets'])
            totals.update({key: stats[key] for key in ('syn_without_ack', 'tcp_streams')})
            entry['statistics'] = {key: value for key, value in stats.items() if key != 'source_hashes'}
            entry['statistics']['unique_sources'] = len(stats['source_hashes'])
        days.append(entry)
    manifests = []
    for p in sorted((root / 'upload_state').glob('octoprint_week_*.json')):
        m = read_json(p)
        metadata = read_json(root / 'pcap' / p.stem / 'metadata.json', {})
        manifests.append({**m, 'missing_dates': metadata.get('missing_dates'),
                          'has_local_archive': (root / 'archives' / m['archive']).is_file()})
    start = date.fromisoformat(identity['start_date'])
    current_week = week_for(today, start)
    _, gaps = coverage(week_dates(current_week, start), history, until=current_time)
    present = [entry for entry in days if 'file' in entry]
    atomic_json(root / 'state' / 'network.json', {
        'deployment': identity, 'current_week': current_week, 'known_gaps': gaps,
        'storage': disk(root, cfg['storage']), 'category_bytes': category_usage(root), 'totals': {'captured_packets': sum(d['packets'] for d in present),
            'captured_bytes': sum(d['captured_bytes'] for d in present), 'analysis_days': counts_available,
            'unique_sources': len(aggregate_ips) if counts_available else None,
            'unique_sources_lower_bound': sources_truncated,
            'syn_without_ack': totals['syn_without_ack'] if counts_available else None,
            'tcp_streams_by_day_total': totals['tcp_streams'] if counts_available else None,
            'protocol_packets': protocols.most_common(40), 'destination_port_packets': ports.most_common(40)},
        'daily': days, 'weeks': manifests,
        'last_successful_backup': max((m.get('verified_at', '') for m in manifests), default='') or None,
        'updated_at': timestamp()})


def maintain(root, cfg, *, wall=None, finalize=final_day):
    wall = wall or now()
    identity = read_json(root / 'deployment.json')
    start = date.fromisoformat(identity['start_date'])
    today = wall.date()
    for directory in (root / 'archives', *(root / 'pcap').glob('octoprint_week_*')):
        for temporary in directory.glob('.incomplete-*'):
            # No other finalizer can hold this lock. Preserve stale partial files
            # from a very recent failed run for diagnosis without counting them as evidence.
            if not temporary.is_symlink() and time.time() - temporary.stat().st_mtime > 86400:
                temporary.unlink()
    all_days = {date.fromisoformat(path.name[:10]) for path in (root / 'segments').iterdir()
                if SEGMENT.fullmatch(path.name)}
    for day in sorted(all_days):
        if start <= day and eligible(day, wall):
            finalize(root, day, start, identity['deployment_id'])
    history = collector_history(root)
    for week in range(1, week_for(today, start)):
        days = week_dates(week, start)
        if eligible(days[-1], wall) and not any(
                read_json(root / 'analysis' / f'{d.isoformat()}.json') is None and d in all_days for d in days):
            weekly_archive(root, week, days, identity, cfg, history)
    publish_summary(root, cfg, identity, today, wall, history)


def main():
    require_mount()
    cfg = config()
    try:
        with lock(ROOT / 'state' / 'maintenance.lock', wait=False):
            maintain(ROOT, cfg)
    except BlockingIOError:
        logging.info('Evidence maintenance already running')


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    main()
