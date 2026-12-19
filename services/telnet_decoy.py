"""Bounded Telnet printer-console decoy; never executes host commands."""

import argparse
from services import decoy_accounts
from services.console_menu import ConsoleMenu, MENU
import os
from pathlib import Path
import signal
import socket
import threading
from uuid import uuid4

from services.probe_log import CountingSocket, probe
from telemetry.normalizer import normalize_event
from telemetry.sqlite_storage import SQLiteStorage
from services.printer_control import PrinterControl, ControlError, FILENAME, MAX_UPLOAD
from core.gcode_files import safe_label
from services.command_features import command_features
from services.console_system import system_reply


IAC = 255
PROMPT = b'pi@mainsailos:~$ '
MAX_COMMAND = 4096


def command_metadata(command):
    name = command.strip().split(' ', 1)[0][:64]
    if not name or any(not (c.isalnum() or c in '._/-?') for c in name):
        name = '[other]'
    return {'command': name, 'length': len(command), **command_features(command)}


def response(command, control=None):
    """Return a bounded printer-console reply without host commands."""
    synthetic = system_reply(command)
    if synthetic is not None:
        return synthetic, False
    verb = command.strip().split(' ', 1)[0].lower()
    if verb in ('exit', 'logout'):
        return b'logout\r\n', True
    if verb in ('', 'help', '?'):
        if control is not None and verb:
            reply, _ = control.execute('help')
            return (reply + '\r\n').encode(), False
        return b'Commands: help, status, M105, M114, M115, G28, G0, G1, G90, G91, M82, M83, M104, M140, connect, start, pause, resume, cancel, ls, pwd, whoami, exit\r\n', False
    if control is not None and verb == 'ls':
        command = 'files'
        verb = 'files'
    if control is not None and verb not in ('pwd', 'whoami'):
        try:
            reply, _ = control.execute(command)
            return (str(reply).replace('\n', '\r\n') + '\r\n').encode(), False
        except ControlError as error:
            return (str(error) + '\r\n').encode(), False
    if verb in ('status', 'm105'):
        return b'Printer: idle\r\nT:25.0 /0.0 B:25.0 /0.0\r\n', False
    if verb == 'm115':
        return b'FIRMWARE_NAME:Klipper v0.12.0 PROTOCOL_VERSION:1.0\r\n', False
    if verb == 'ls':
        return b'jobs  logs  printer.cfg\r\n', False
    if verb == 'pwd':
        return b'/home/pi\r\n', False
    if verb == 'whoami':
        return b'pi\r\n', False
    return b'Unknown command\r\n', False


def read_line(client, limit, echo, line_state):
    """Read one bounded Telnet line while discarding protocol negotiations."""
    buffer = bytearray()
    state = 'data'
    overflow = False
    while True:
        chunk = client.recv(1)
        if not chunk:
            return None, overflow
        byte = chunk[0]
        if line_state['skip_lf']:
            line_state['skip_lf'] = False
            if byte == 10:
                continue
        if state == 'iac':
            if byte == IAC:
                state = 'data'
            elif byte == 250:  # SB: subnegotiation until IAC SE.
                state = 'sub'
            elif byte in (251, 252, 253, 254):
                state = 'option'
            else:
                state = 'data'
            continue
        if state == 'option':
            state = 'data'
            continue
        if state == 'sub':
            if byte == IAC:
                state = 'sub_iac'
            continue
        if state == 'sub_iac':
            state = 'data' if byte == 240 else 'sub'
            continue
        if byte == IAC:
            state = 'iac'
        elif byte in (10, 13):
            line_state['skip_lf'] = byte == 13
            client.sendall(b'\r\n')
            return buffer.decode('utf-8', 'replace'), overflow
        elif byte in (8, 127):
            if buffer:
                buffer.pop()
                if echo:
                    client.sendall(b'\b \b')
        elif 32 <= byte <= 126 or byte >= 128:
            if len(buffer) < limit:
                buffer.append(byte)
                if echo:
                    client.sendall(bytes((byte,)))
            else:
                overflow = True


def serve(host, port, username, password, database, instance_id, platform, ready_file=None, control=None):
    stop = threading.Event()
    active = set()
    active_lock = threading.Lock()
    workers = set()
    workers_lock = threading.Lock()
    slots = threading.BoundedSemaphore(32)
    with SQLiteStorage(database) as storage:
        def emit(kind, action, outcome, session_id, metadata):
            event = normalize_event({'source': 'telnet', 'event_type': kind,
                'action': action, 'outcome': outcome, 'simulation': True,
                'session_id': session_id, 'metadata': metadata},
                instance_id=instance_id, platform=platform)
            storage.write_batch([event])

        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((host, port))
        listener.listen(32)
        listener.settimeout(0.5)

        def shutdown(*_):
            stop.set()
            listener.close()
            with active_lock:
                for client in tuple(active):
                    client.close()

        signal.signal(signal.SIGTERM, shutdown)
        signal.signal(signal.SIGINT, shutdown)
        signal.signal(signal.SIGHUP, shutdown)

        def handle(client, peer):
            session_id = str(uuid4())
            opened = False
            attempted = False
            client = CountingSocket(client)
            line_state = {'skip_lf': False}
            try:
                client.settimeout(30)
                with active_lock:
                    active.add(client)
                # WILL ECHO / WILL SUPPRESS-GO-AHEAD; password itself is never echoed.
                client.sendall(bytes((IAC, 251, 1, IAC, 251, 3)))
                client.sendall(b'\r\nDebian GNU/Linux 12\r\n')
                for _ in range(3):
                    client.sendall(b'mainsailos login: ')
                    candidate, over_user = read_line(client, 64, True, line_state)
                    if candidate is None:
                        return
                    client.sendall(b'Password: ')
                    secret, over_password = read_line(client, 128, False, line_state)
                    if secret is None:
                        return
                    accepted = not (over_user or over_password) and decoy_accounts.accepts(
                        candidate, secret, username, password,
                        control is not None and decoy_accounts.enabled(platform))
                    attempted = True
                    emit('telnet.auth', 'password', 'accepted' if accepted else 'rejected',
                         session_id, {'username': candidate[:64], 'peer': peer[0]})
                    if accepted:
                        break
                    client.sendall(b'Login incorrect\r\n')
                else:
                    return
                opened = True
                emit('telnet.session', 'open', 'accepted', session_id, {'peer': peer[0]})
                client.sendall((MENU if control is not None else b'') + PROMPT)
                upload_name = None
                upload_lines = bytearray()
                menu = ConsoleMenu()
                while not stop.is_set():
                    command, truncated = read_line(client, MAX_COMMAND, True, line_state)
                    if command is None:
                        break
                    if upload_name is not None and command.strip().lower() in ('back', 'menu'):
                        upload_name = None
                        upload_lines.clear()
                        client.sendall(b'Upload discarded.\r\n' + MENU + PROMPT)
                        continue
                    if upload_name is not None:
                        if command == '.':
                            try:
                                reply = (control.upload(upload_name, bytes(upload_lines)) + '\r\n').encode()
                                outcome = 'accepted'
                            except ControlError as error:
                                reply = (str(error) + '\r\n').encode()
                                outcome = 'rejected'
                            emit('telnet.upload', 'upload', outcome, session_id,
                                 {'filename': upload_name, 'bytes': len(upload_lines)})
                            upload_name = None
                            upload_lines.clear()
                            client.sendall(reply + MENU + PROMPT)
                        elif truncated or len(upload_lines) + len(command.encode()) + 1 > MAX_UPLOAD:
                            upload_name = None
                            upload_lines.clear()
                            client.sendall(b'G-code upload exceeds the limit\r\n' + PROMPT)
                        else:
                            upload_lines.extend(command.encode() + b'\n')
                        continue
                    if control is not None and not truncated:
                        command, menu_reply = menu.select(command)
                        if menu_reply is not None:
                            client.sendall(menu_reply + PROMPT)
                            continue
                    if command:
                        emit('telnet.command', 'execute', 'observed', session_id,
                             {**command_metadata(command), 'truncated': truncated})
                    if command.lower().startswith('upload '):
                        name = command[7:].strip()
                        if control is not None and FILENAME.fullmatch(name):
                            upload_name = name
                            client.sendall(b'Paste G-code; finish with a single . line\r\n')
                        else:
                            emit('telnet.upload', 'upload', 'rejected', session_id,
                                 {'filename': safe_label(name), 'reason': 'Unsupported G-code filename'})
                            client.sendall(b'Use upload NAME.gcode\r\n' + PROMPT)
                        continue
                    reply, should_exit = response(command, control)
                    client.sendall(reply)
                    if should_exit:
                        break
                    client.sendall((MENU if control is not None else b'') + PROMPT)
            except (OSError, UnicodeError):
                pass
            finally:
                if opened:
                    emit('telnet.session', 'close', 'completed', session_id, {'peer': peer[0]})
                elif not attempted:
                    # Port scan or service probe: connected without logging in.
                    outcome, metadata = probe('telnet', port, peer[0], client.received, client.started)
                    try:
                        emit('network.connection', 'connect', outcome, session_id, metadata)
                    except Exception:
                        pass
                with active_lock:
                    active.discard(client)
                client.close()
                with workers_lock:
                    workers.discard(threading.current_thread())
                slots.release()

        try:
            if ready_file:
                Path(ready_file).write_text('ready')
            while not stop.is_set():
                try:
                    client, peer = listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    if stop.is_set():
                        break
                    raise
                if slots.acquire(blocking=False):
                    worker = threading.Thread(target=handle, args=(client, peer), daemon=True)
                    with workers_lock:
                        workers.add(worker)
                    worker.start()
                else:
                    client.close()
        finally:
            shutdown()
            with workers_lock:
                pending = tuple(workers)
            for worker in pending:
                worker.join(timeout=2)
            if ready_file:
                Path(ready_file).unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Run the HoneyPrint Telnet decoy service.')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=2323)
    parser.add_argument('--database', type=Path, required=True)
    parser.add_argument('--instance-id', required=True)
    parser.add_argument('--platform', required=True)
    parser.add_argument('--ready-file', type=Path)
    parser.add_argument('--control-port', type=int)
    parser.add_argument('--runtime-dir', type=Path)
    args = parser.parse_args(argv)
    username = os.environ.pop('HONEYPRINT_TELNET_USERNAME', None)
    password = os.environ.pop('HONEYPRINT_TELNET_PASSWORD', None)
    if not username or not password:
        parser.error('Telnet credentials are missing')
    control = PrinterControl(args.platform, args.control_port, args.runtime_dir, args.instance_id) if args.control_port else None
    serve(args.host, args.port, username, password, args.database,
          args.instance_id, args.platform, args.ready_file, control)


if __name__ == '__main__':
    main()
