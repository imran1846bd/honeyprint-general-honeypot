"""Capture bounded G-code artifacts as data, without executing uploaded code."""
import hashlib
from core.gcode_files import MAX_NAME_BYTES


MAX_JOB_BYTES = 1048576


def job_intake(content, *, name='job.gcode'):
    if type(content) is not bytes or not 1 <= len(content) <= MAX_JOB_BYTES:
        raise ValueError('Job must contain at most one MiB of bytes')
    if not isinstance(name, str) or not 1 <= len(name.encode('utf-8')) <= MAX_NAME_BYTES or any(c in name for c in '/\\\x00'):
        raise ValueError('Invalid artifact name')
    if b'\x00' in content: raise ValueError('Binary jobs are unsupported')
    # Slicers may include non-UTF-8 bytes in comments. Parse only the command portion.
    commands = tuple(line.split(b';', 1)[0].strip().decode('utf-8') for line in content.splitlines())
    commands = tuple(line for line in commands if line)
    if not commands or len(commands) > 10000 or any(len(line) > 4096 for line in commands):
        raise ValueError('Job command limits exceeded')
    return {'name': name, 'sha256': hashlib.sha256(content).hexdigest(),
            'size_bytes': len(content), 'commands': commands, 'stage': 'job_intake'}
