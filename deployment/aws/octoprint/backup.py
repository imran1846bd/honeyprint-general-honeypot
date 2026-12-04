"""Retryable private S3 backup, with streamed remote SHA-256 verification."""
from datetime import date, datetime, timedelta
import io
import json
import logging
from pathlib import Path

from deployment.aws.octoprint.common import ROOT, atomic_json, config, lock, now, read_json, require_mount, timestamp
from deployment.aws.octoprint.evidence import WEEK, hash_stream, sha256


class S3Backup:
    def __init__(self, settings, identity, client=None):
        if client is None:
            import boto3
            from botocore.config import Config
            session = boto3.Session()
            credentials = session.get_credentials()
            if credentials is None or credentials.method != 'iam-role':
                raise RuntimeError('The HoneyPrint S3 worker requires the EC2 instance profile')
            client = session.client('s3', region_name=settings['region'], config=Config(
                retries={'mode': 'standard', 'total_max_attempts': 5}, connect_timeout=10, read_timeout=60,
                ignore_configured_endpoint_urls=True))
        self.client = client
        self.bucket = settings['bucket']
        self.prefix = f"{settings['prefix']}/octoprint/{identity['deployment_id']}"
        self.encryption = {'ServerSideEncryption': settings['encryption']}
        if settings['kms_key_id']:
            self.encryption['SSEKMSKeyId'] = settings['kms_key_id']

    def head(self, key):
        from botocore.exceptions import ClientError
        try:
            return self.client.head_object(Bucket=self.bucket, Key=key)
        except ClientError as error:
            code = error.response['Error']['Code']
            if code in ('NoSuchKey', '404', 'NotFound'):
                return None
            if code in ('403', 'AccessDenied'):
                # Prefix-scoped ListBucket can yield 403 for a missing object.
                listing = self.client.list_objects_v2(Bucket=self.bucket, Prefix=key, MaxKeys=1)
                if not any(item['Key'] == key for item in listing.get('Contents', ())):
                    return None
            raise

    def verify(self, key, length, digest, head=None):
        from contextlib import closing
        head = head or self.head(key)
        if (not head or head['ContentLength'] != length or head.get('Metadata', {}).get('sha256') != digest
                or head.get('ServerSideEncryption') != self.encryption['ServerSideEncryption']
                or ('SSEKMSKeyId' in self.encryption
                    and head.get('SSEKMSKeyId') != self.encryption['SSEKMSKeyId'])):
            raise RuntimeError('S3 object metadata, size, or encryption does not match')
        options = {'Bucket': self.bucket, 'Key': key}
        if head.get('VersionId'):
            options['VersionId'] = head['VersionId']
        with closing(self.client.get_object(**options)['Body']) as stream:
            if hash_stream(stream) != digest:
                raise RuntimeError('S3 object SHA-256 verification failed')
        return head.get('VersionId')

    def archive(self, path, state):
        from boto3.s3.transfer import TransferConfig
        key = f"{self.prefix}/archives/{state['archive']}"
        head = self.head(key)
        if not head:
            self.client.upload_file(str(path), self.bucket, key,
                ExtraArgs={**self.encryption, 'Metadata': {'sha256': state['sha256']},
                           'ChecksumAlgorithm': 'SHA256', 'ContentType': 'application/gzip'},
                Config=TransferConfig(multipart_threshold=64 << 20, multipart_chunksize=32 << 20,
                                      max_concurrency=2))
        version = self.verify(key, state['bytes'], state['sha256'], head)
        return {'bucket': self.bucket, 'object_key': key, 'version_id': version}

    def manifest(self, name, state):
        from hashlib import sha256 as digest
        payload = (json.dumps(state, sort_keys=True, indent=2) + '\n').encode()
        hash_value = digest(payload).hexdigest()
        key = f'{self.prefix}/manifests/{name}'
        head = self.head(key)
        if not head:
            self.client.put_object(Bucket=self.bucket, Key=key, Body=io.BytesIO(payload),
                                   IfNoneMatch='*', ChecksumAlgorithm='SHA256', **self.encryption,
                                   ContentType='application/json', Metadata={'sha256': hash_value})
        self.verify(key, len(payload), hash_value, head)


def backup(root, cfg, *, force=False, client=None):
    settings = cfg['s3']
    if not settings['bucket']:
        return
    from botocore.exceptions import BotoCoreError, ClientError
    identity = read_json(root / 'deployment.json')
    remote = S3Backup(settings, identity, client)
    failed = False
    for path in sorted((root / 'upload_state').glob('*.json')):
        if not WEEK.fullmatch(path.stem):
            continue
        state = read_json(path)
        if state.get('upload_status') == 'verified':
            if state['bucket'] != settings['bucket'] or not state['object_key'].startswith(remote.prefix + '/archives/'):
                raise RuntimeError('Verified backup destination changed. Restore original S3 settings.')
            continue
        if not force and state.get('retry_at') and now() < datetime.fromisoformat(state['retry_at']):
            continue
        archive = root / 'archives' / f'{path.stem}.tar.gz'
        try:
            if state['archive'] != archive.name or sha256(archive) != state['sha256']:
                raise RuntimeError('Local archive SHA-256 does not match')
            # Persist the verified archive result before attempting the manifest, so retry
            # remains deterministic even if AWS accepted a response just before interruption.
            if 'remote_archive' not in state:
                state['remote_archive'] = {'archive': state['archive'], 'sha256': state['sha256'],
                    'bytes': state['bytes'], 'created_at': state['created_at'], 'week': state['week'],
                    **remote.archive(archive, state), 'verified_at': timestamp()}
                atomic_json(path, state)
            data = state['remote_archive']
            if data['bucket'] != settings['bucket'] or not data['object_key'].startswith(remote.prefix + '/archives/'):
                raise RuntimeError('Pending backup destination changed')
            remote.manifest(path.name, data)
            atomic_json(path, {**data, 'upload_status': 'verified'})
        except (RuntimeError, OSError, BotoCoreError, ClientError) as error:
            count = min(state.get('attempts', 0) + 1, 30)
            wait = min(86400, settings['retry_seconds'] * (2 ** min(count - 1, 10)))
            atomic_json(path, {**state, 'upload_status': 'retry', 'attempts': count,
                              'retry_at': (now() + timedelta(seconds=wait)).isoformat(),
                              'last_error_at': timestamp(), 'error_type': type(error).__name__})
            logging.error('Backup retry scheduled for %s (%s)', path.stem, type(error).__name__)
            failed = True
    return not failed


def prune(root, cfg):
    retention = cfg['storage']['retention_days']
    if not retention:
        return
    from deployment.aws.octoprint.evidence import DAY
    remote = S3Backup(cfg['s3'], read_json(root / 'deployment.json'))
    cutoff = now() - timedelta(days=retention)
    for path in sorted((root / 'upload_state').glob('*.json')):
        if not WEEK.fullmatch(path.stem):
            continue
        state = read_json(path)
        if state.get('upload_status') != 'verified' or state.get('local_pruned') or not state.get('verified_at'):
            continue
        if datetime.fromisoformat(state['verified_at']) > cutoff:
            continue
        metadata = read_json(root / 'pcap' / path.stem / 'metadata.json', {})
        if not metadata or date.fromisoformat(metadata['week_end_date']) >= cutoff.date():
            continue
        archive = root / 'archives' / f'{path.stem}.tar.gz'
        if state['bucket'] != remote.bucket or state['object_key'] != f'{remote.prefix}/archives/{archive.name}':
            raise RuntimeError('Remote backup location changed before retention')
        remote.verify(state['object_key'], state['bytes'], state['sha256'])
        for info in metadata['daily_files']:
            name = info['file']
            if not DAY.fullmatch(name):
                raise RuntimeError('Invalid daily manifest path')
            cache = root / 'analysis' / f'{Path(name).stem}.json'
            entry = read_json(cache)
            # Only the redundant validated original segments get removed. The
            # finalized daily PCAP remains available for authorized downloads.
            if sha256(root / 'pcap' / path.stem / name) != info['sha256']:
                raise RuntimeError('Daily evidence changed before retention')
            for segment in set(entry['segments']) - set(entry['invalid_segments']):
                from deployment.aws.octoprint.capture import SEGMENT
                if SEGMENT.fullmatch(segment) and segment.startswith(Path(name).stem + '_part_'):
                    (root / 'segments' / segment).unlink(missing_ok=True)
        archive.unlink(missing_ok=True)
        atomic_json(path, {**state, 'local_pruned': True})


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--force', action='store_true')
    args = parser.parse_args()
    require_mount()
    cfg = config()
    try:
        with lock(ROOT / 'state' / 'upload.lock', wait=False):
            success = backup(ROOT, cfg, force=args.force)
            if success and cfg['storage']['retention_days']:
                with lock(ROOT / 'state' / 'maintenance.lock'):
                    prune(ROOT, cfg)
    except BlockingIOError:
        logging.info('S3 backup already running')
        return 0
    return 1 if success is False else 0


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(main())
