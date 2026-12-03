"""Private content-addressed G-code evidence; never import or execute artifacts."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import stat
import tempfile
import threading


class ArtifactStorage:
    def __init__(self, root, *, max_bytes=104857600, max_artifacts=1000, max_file_bytes=1048576):
        if (max_bytes is not None and (type(max_bytes) is not int or max_bytes < 1)) or type(max_artifacts) is not int or not 1 <= max_artifacts <= 10000:
            raise ValueError('Invalid artifact retention limits')
        if max_file_bytes is not None and (type(max_file_bytes) is not int or max_file_bytes < 1):
            raise ValueError('Invalid per-file artifact limit')
        self.max_file_bytes = max_file_bytes
        self.max_bytes, self.max_artifacts = max_bytes, max_artifacts
        self._lock = threading.RLock()
        self.root = Path(root).absolute()
        if self.root.is_symlink(): raise ValueError('Artifact directory cannot be a symlink')
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not self.root.is_dir(): raise ValueError('Artifact root must be a directory')

    def store(self, content):
        with self._lock:
            return self._store(content)

    def _store(self, content):
        if type(content) is not bytes or not content or (self.max_file_bytes is not None and len(content) > self.max_file_bytes):
            raise ValueError('Artifact exceeds the configured per-file byte limit')
        digest = hashlib.sha256(content).hexdigest()
        destination = self.root / (digest + '.gcode')
        if destination.exists() or destination.is_symlink():
            if self.read(digest) != content: raise ValueError('Artifact content conflict')
            return {'sha256': digest, 'size_bytes': len(content), 'artifact': destination.name}
        files = list(self.root.glob('*.gcode'))
        if len(files) >= self.max_artifacts or (self.max_bytes is not None and sum(p.lstat().st_size for p in files) + len(content) > self.max_bytes):
            raise ValueError('Artifact retention limit reached')
        fd, name = tempfile.mkstemp(prefix='.pending-', dir=self.root)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(content); stream.flush(); os.fsync(stream.fileno())
            try:
                os.link(name, destination)
            except FileExistsError:
                if self.read(digest) != content: raise ValueError('Artifact content conflict')
            directory = os.open(self.root, os.O_RDONLY)
            try: os.fsync(directory)
            finally: os.close(directory)
        finally:
            Path(name).unlink(missing_ok=True)
        return {'sha256': digest, 'size_bytes': len(content), 'artifact': destination.name}

    def store_file(self, source, start, length, expected_digest=None):
        """Retain a validated file slice without loading the G-code into memory."""
        if type(start) is not int or type(length) is not int or start < 0 or length < 1:
            raise ValueError('Invalid artifact range')
        if self.max_file_bytes is not None and length > self.max_file_bytes:
            raise ValueError('Artifact exceeds the configured per-file byte limit')
        with self._lock:
            fd, name = tempfile.mkstemp(prefix='.pending-', dir=self.root)
            digest = hashlib.sha256()
            try:
                # G-code is text, but slicers may write non-UTF-8 comments (e.g. a latin-1 '°').
                # Only NUL bytes, which never occur in text G-code, are refused.
                with os.fdopen(fd, 'wb') as output, open(source, 'rb') as input_file:
                    input_file.seek(start)
                    remaining = length
                    while remaining:
                        chunk = input_file.read(min(1048576, remaining))
                        if not chunk: raise ValueError('Incomplete G-code content')
                        if b'\0' in chunk: raise ValueError('Binary content is not G-code text')
                        digest.update(chunk)
                        output.write(chunk)
                        remaining -= len(chunk)
                    output.flush(); os.fsync(output.fileno())
                checksum = digest.hexdigest()
                destination = self.root / (checksum + '.gcode')
                if expected_digest is not None and checksum != expected_digest:
                    raise ValueError('G-code checksum mismatch')
                if not destination.exists() and not destination.is_symlink():
                    files = list(self.root.glob('*.gcode'))
                    if len(files) >= self.max_artifacts or (self.max_bytes is not None and
                            sum(p.lstat().st_size for p in files) + length > self.max_bytes):
                        raise ValueError('Artifact retention limit reached')
                    try:
                        os.link(name, destination)
                    except FileExistsError:
                        pass
                    else:
                        directory = os.open(self.root, os.O_RDONLY)
                        try:
                            os.fsync(directory)
                        finally:
                            os.close(directory)
                        return {'sha256': checksum, 'size_bytes': length, 'artifact': destination.name}
                with self.open_verified(checksum) as (_, size):
                    if size != length:
                        raise ValueError('Artifact content conflict')
                return {'sha256': checksum, 'size_bytes': length, 'artifact': destination.name}
            finally:
                Path(name).unlink(missing_ok=True)

    @contextmanager
    def _open(self, digest):
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
            raise ValueError('Invalid artifact identity')
        path = self.root / (digest + '.gcode')
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError('Artifact must be a regular file')
            if self.max_file_bytes is not None and info.st_size > self.max_file_bytes:
                raise ValueError('Artifact exceeds the configured per-file byte limit')
            yield stream, info.st_size

    def read(self, digest, *, max_bytes=None):
        with self._open(digest) as (stream, size):
            if max_bytes is not None and size > max_bytes:
                raise ValueError('Artifact exceeds the read limit')
            content = stream.read(size + 1)
            if len(content) != size or hashlib.sha256(content).hexdigest() != digest:
                raise ValueError('Artifact integrity check failed')
            return content

    @contextmanager
    def open_verified(self, digest):
        """Verify and rewind an artifact for a bounded-memory download."""
        with self._open(digest) as (stream, size):
            if hashlib.file_digest(stream, 'sha256').hexdigest() != digest:
                raise ValueError('Artifact integrity check failed')
            stream.seek(0)
            yield stream, size
