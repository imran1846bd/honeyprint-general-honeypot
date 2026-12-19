"""Fixed synthetic system replies for the printer decoy; no host access."""

REPLIES = {
    'uname': 'Linux',
    'uname -a': 'Linux mainsailos 6.1.21-v8+ #1642 SMP PREEMPT aarch64 GNU/Linux',
    'uname -r': '6.1.21-v8+',
    'uname -m': 'aarch64',
    'hostname': 'mainsailos',
    'id': 'uid=1000(pi) gid=1000(pi) groups=1000(pi),20(dialout),27(sudo)',
    'whoami': 'pi',
    'pwd': '/home/pi',
    'cat /etc/passwd': (
        'root:x:0:0:root:/root:/bin/bash\n'
        'daemon:x:1:1:daemon:/usr/sbin:/usr/sbin/nologin\n'
        'www-data:x:33:33:www-data:/var/www:/usr/sbin/nologin\n'
        'nobody:x:65534:65534:nobody:/nonexistent:/usr/sbin/nologin\n'
        'pi:x:1000:1000:,,,:/home/pi:/bin/bash'
    ),
}


def system_reply(command):
    """Accept only exact listed commands, optionally separated by semicolons.

    Validate the entire line before returning any output. Shell expansions,
    redirects, pipes and arbitrary file paths are never interpreted.
    """
    if not isinstance(command, str) or len(command) > 4096:
        return None
    parts = command.split(';')
    if len(parts) > 16:
        return None
    names = [' '.join(part.split()) for part in parts]
    if not names or any(name not in REPLIES for name in names):
        return None
    return ('\n'.join(REPLIES[name] for name in names).replace('\n', '\r\n') + '\r\n').encode()
