"""Reserve standard Mac loopback ports and pass them to unprivileged services."""
from contextlib import ExitStack
import http.client
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory

WEB_PORTS = (80, 443)


def bind_aliases(path, ports=None):
    if os.geteuid() != 0:
        raise RuntimeError('Binding standard Mac service ports requires sudo')
    with ExitStack() as stack:
        sockets = []
        for port in ports if ports is not None else WEB_PORTS:
            listener = stack.enter_context(socket.socket())
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(('127.0.0.1', port))
            sockets.append(listener)
        channel = stack.enter_context(socket.socket(socket.AF_UNIX))
        channel.settimeout(5)
        channel.connect(path)
        socket.send_fds(channel, [b'M'], [listener.fileno() for listener in sockets])
        # On Darwin the listener can become unusable if its original owner
        # exits while the descriptors are still queued on the Unix socket.
        if channel.recv(1) != b'A':
            raise RuntimeError('The launcher did not acknowledge the listening sockets')


def acquire_aliases(ports=None):
    ports = WEB_PORTS if ports is None else ports
    with TemporaryDirectory(prefix='hp-web-', dir='/tmp') as temp, socket.socket(socket.AF_UNIX) as control:
        path = str(Path(temp) / 'bind')
        control.bind(path)
        control.listen(1)
        control.settimeout(5)
        command = ['/usr/bin/sudo', '-n', sys.executable, '-I', str(Path(__file__).resolve()), path, *map(str, ports)]
        with subprocess.Popen(command) as helper, ExitStack() as stack:
            try:
                with control.accept()[0] as channel:
                    channel.settimeout(5)
                    marker, descriptors, _, _ = socket.recv_fds(channel, 1, len(ports))
                    if marker != b'M' or len(descriptors) != len(ports):
                        for fd in descriptors:
                            os.close(fd)
                        raise RuntimeError('The local web port helper returned an incomplete result')
                    listeners = [stack.enter_context(socket.socket(fileno=fd)) for fd in descriptors]
                    if [listener.getsockname() for listener in listeners] != [('127.0.0.1', port) for port in ports]:
                        raise RuntimeError('The local web port helper returned incorrect listeners')
                    channel.sendall(b'A')
                if helper.wait(timeout=5):
                    raise RuntimeError('The local web port helper could not finish the handoff')
            except TimeoutError as error:
                raise RuntimeError(f'Could not reserve local TCP ports {ports}. Check the helper output above.') from error
            finally:
                if helper.poll() is None:
                    helper.terminate()
            stack.pop_all()
            return listeners


def prepare_certificate(directory):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    certificate, key = directory / 'localhost.crt', directory / 'localhost.key'
    if certificate.exists() != key.exists():
        raise RuntimeError(f'Incomplete local TLS certificate in {directory}')
    if not certificate.exists():
        with TemporaryDirectory(dir=directory) as temp:
            scratch = Path(temp)
            config = scratch / 'openssl.cnf'
            config.write_text('[req]\ndistinguished_name = dn\nx509_extensions = extensions\n'
                              '[dn]\n[extensions]\nsubjectAltName = DNS:localhost,IP:127.0.0.1\n')
            subprocess.run(['/usr/bin/openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                            '-days', '365', '-subj', '/CN=localhost', '-config', str(config),
                            '-keyout', str(scratch/'key'), '-out', str(scratch/'cert')],
                           check=True, timeout=30, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            (scratch/'key').chmod(0o600)
            (scratch/'key').replace(key)
            (scratch/'cert').replace(certificate)
    return certificate, key


def verify_aliases(certificate):
    trusted = ssl.create_default_context(cafile=str(certificate))
    http_connection = http.client.HTTPConnection('127.0.0.1', 80, timeout=3)
    https_connection = http.client.HTTPSConnection('127.0.0.1', 443, context=trusted, timeout=3)
    for port, connection in zip(WEB_PORTS, (http_connection, https_connection), strict=True):
        try:
            connection.request('GET', '/config.json')
            response = connection.getresponse()
            if response.status != 200 or json.loads(response.read(4096))['port'] != port:
                raise RuntimeError(f'Mainsail did not report the expected port on TCP {port}')
        except OSError as error:
            raise RuntimeError(f'Mainsail startup check failed on TCP {port}: {error}') from error
        finally:
            connection.close()


if __name__ == '__main__':
    try:
        ports = tuple(map(int, sys.argv[2:]))
        if not ports or len(set(ports)) != len(ports) or set(ports) - {22, 23, *WEB_PORTS}:
            raise SystemExit('Only Mac loopback service ports 22, 23, 80 and 443 are supported')
        bind_aliases(sys.argv[1], ports)
    except OSError as error:
        raise SystemExit(f'Could not reserve local service ports: {error.strerror}') from error
