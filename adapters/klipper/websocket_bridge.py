"""Bounded RFC 6455 text frames forwarded to a real Moonraker WebSocket."""
import base64
import hashlib
import json
import math
import re
from core.gcode_files import safe_label, valid_directory, valid_gcode_name
import select
import struct
import threading
import time
from adapters.klipper.native_transport import websocket

MAX_MESSAGE=1048576
MAX_BATCH=100  # Mainsail groups up to 100 file metadata lookups.
RPC_METHODS={
 'server.connection.identify','server.info','server.config','server.gcode_store','server.temperature_store',
 'server.database.list','server.database.get_item','server.database.post_item','server.database.delete_item',
 'server.files.list','server.files.get_directory','server.files.metadata','server.files.delete_file',
 'server.files.move','server.files.copy','server.files.post_directory','server.files.delete_directory',
 'server.history.list','server.history.totals','server.history.reset_totals','server.history.delete_job',
 'server.webcams.list','server.webcams.get_item','server.webcams.post_item','server.webcams.delete_item',
 'server.announcements.list','server.announcements.dismiss','server.job_queue.status',
 'printer.info','printer.objects.list','printer.objects.query','printer.objects.subscribe',
 'printer.gcode.help','printer.gcode.script','printer.query_endstops.status',
 'printer.print.start','printer.print.pause','printer.print.resume','printer.print.cancel',
 'printer.emergency_stop','printer.restart','printer.firmware_restart',
 'machine.system_info','machine.proc_stats','machine.update.status','access.oneshot_token',
}


def command_events(script, emit):
    recorded = False
    for line in script.splitlines()[:1000]:
        words=line.split(';',1)[0].split()
        if words:
            code=words[0].upper()
            code=code if re.fullmatch(r'[GMT][0-9]{1,5}(?:\.[0-9]{1,2})?',code) else 'other'
            metadata={'gcode':code}
            if code!='other':
                # Only the numeric values (e.g. M104 S450), never free text, so a
                # temperature or move outside the safe range can be recognised.
                for word in words[1:9]:
                    match=re.fullmatch(r'([XYZEFSP])([+-]?\d+(?:\.\d*)?|[+-]?\.\d+)',word,re.I)
                    if match:
                        value = float(match.group(2))
                        if math.isfinite(value):
                            metadata['parameter_'+match.group(1).lower()] = value
            emit({'source':'klipper','event_type':'printer.command','action':'submit',
                  'outcome':'observed','simulation':True,'metadata':metadata})
            recorded = True
    return recorded


def read_exact(stream,size):
    data=bytearray()
    while len(data)<size:
        part=stream.read(size-len(data))
        if not part: raise EOFError()
        data.extend(part)
    return bytes(data)


def read_frame(stream):
    a,b=read_exact(stream,2)
    opcode=a&15;final=bool(a&128)
    if a&112 or not b&128 or opcode not in (0,1,8,9,10): raise ValueError('Invalid frame')
    size=b&127
    if size==126: size=struct.unpack('!H',read_exact(stream,2))[0]
    elif size==127:
        size=struct.unpack('!Q',read_exact(stream,8))[0]
        if size& (1<<63): raise ValueError('Invalid frame length')
    if size>MAX_MESSAGE or (opcode>=8 and (not final or size>125)): raise ValueError('Frame limit')
    mask=read_exact(stream,4);data=read_exact(stream,size)
    return final,opcode,bytes(value^mask[i%4] for i,value in enumerate(data))


def write_frame(connection,lock,opcode,data):
    size=len(data)
    if size>MAX_MESSAGE: raise ValueError('Frame limit')
    header=bytes([128|opcode])
    if size<126: header+=bytes([size])
    elif size<65536: header+=bytes([126])+struct.pack('!H',size)
    else: header+=bytes([127])+struct.pack('!Q',size)
    with lock: connection.sendall(header+data)


def rpc_files(params):
    """File names an RPC call acts on (print, delete, move, copy), bounded for evidence."""
    if not isinstance(params,dict): return {}
    found={}
    for key in ('filename','path','source','dest'):
        value=params.get(key)
        if isinstance(value,str) and value:
            found[key]=safe_label(value,240,path=True)
    return found


def validate_rpc(message):
    return validate_rpc_item(json.loads(message))


def validate_rpc_item(data):
    if not isinstance(data, dict) or data.get('jsonrpc') != '2.0' or not isinstance(data.get('method'), str):
        raise ValueError('Invalid JSON-RPC request')
    if data.get('id') is not None and type(data['id']) not in (str, int):
        raise ValueError('Invalid JSON-RPC request ID')
    if data['method'] not in RPC_METHODS:
        raise ValueError('Unsupported RPC')
    params=data.get('params',{})
    if not isinstance(params,dict): raise ValueError('Invalid parameters')
    method=data['method']
    if method == 'printer.gcode.script' and not isinstance(params.get('script'), str):
        raise ValueError('Invalid printer command script')
    if method=='printer.print.start':
        filename=params.get('filename','')
        folder,_,name=filename.rpartition('/') if isinstance(filename,str) else ('','',None)
        if not valid_gcode_name(name) or not valid_directory(folder):
            raise ValueError('Prints require a retained G-code filename')
    if method.startswith('server.files.') and method not in ('server.files.list','server.files.metadata'):
        for key in ('path','source','dest'):
            if key in params and (not isinstance(params[key],str) or not (params[key].startswith('gcodes/') or (method=='server.files.get_directory' and params[key]=='gcodes')) or '..' in params[key].split('/')):
                raise ValueError('File operations are limited to G-code storage')
    if method.startswith('server.database.') and method not in ('server.database.list','server.database.get_item'):
        if params.get('namespace') not in ('mainsail','webcams'): raise ValueError('Protected database namespace')
    return data


def check_message(message, emit, background_metadata=None, *, same_origin_browser=False):
    """Validate all members before forwarding a Moonraker JSON-RPC batch."""
    try:
        payload = json.loads(message)
        if isinstance(payload, list) and not 1 <= len(payload) <= MAX_BATCH:
            raise ValueError('Invalid JSON-RPC batch size')
    except (ValueError, RecursionError):
        emit({'source': 'klipper', 'event_type': 'api.request', 'action': 'rpc', 'outcome': 'rejected',
              'simulation': True, 'metadata': {'reason': 'Invalid JSON-RPC message', 'protocol_error': True}})
        return {'jsonrpc': '2.0', 'id': None, 'error': {'code': -32600, 'message': 'Invalid JSON-RPC message'}}

    batch = isinstance(payload, list)
    requests = payload if batch else [payload]
    errors = []
    for rpc in requests:
        try:
            validate_rpc_item(rpc)
        except ValueError as error:
            errors.append(str(error))
        else:
            errors.append(None)
    rejected = any(errors)
    responses = []
    for rpc, error in zip(requests, errors):
        item = rpc if isinstance(rpc, dict) else {}
        method = item.get('method')
        params = item.get('params')
        metadata = rpc_files(params)
        if isinstance(method, str):
            metadata['method'] = safe_label(method, 96)
        if same_origin_browser:
            metadata['same_origin_browser'] = True
        if batch:
            metadata['batch_size'] = len(requests)
        if rejected:
            reason = error or 'Batch contains a refused request'
            metadata['reason'] = reason
            if not isinstance(method, str) or error == 'Invalid JSON-RPC request' or not error:
                metadata['protocol_error'] = True
            ident = item.get('id')
            responses.append({'jsonrpc': '2.0', 'id': ident if type(ident) in (str, int) else None,
                              'error': {'code': -32601 if error == 'Unsupported RPC' else -32600,
                                        'message': reason}})
        background = (not rejected and not batch and method == 'server.files.metadata'
                      and background_metadata is not None and background_metadata((params or {}).get('filename')))
        if not rejected and method == 'printer.gcode.script' and command_events(params['script'], emit):
            metadata['command_captured'] = True
        if not background:
            emit({'source': 'klipper', 'event_type': 'api.request', 'action': 'rpc',
                  'outcome': 'rejected' if rejected else 'observed', 'simulation': True, 'metadata': metadata})
    if rejected:
        return responses if batch else responses[0]
    return None


class StockMetadataLookup:
    """Allow one current-file lookup after a stock filename reaches this browser."""

    def __init__(self, owns):
        self.owns = owns
        self.pending = None
        self.lock = threading.Lock()

    def observe(self, message):
        if 'print_stats' not in message:
            return
        data = json.loads(message)
        if not isinstance(data, dict) or data.get('method') != 'notify_status_update':
            return
        params = data.get('params')
        status = params[0] if isinstance(params, list) and params else None
        job = status.get('print_stats') if isinstance(status, dict) else None
        if isinstance(job, dict) and 'filename' in job:
            name = job['filename']
            with self.lock:
                self.pending = (name, time.monotonic() + 3) if isinstance(name, str) and self.owns(name) else None

    def consume(self, name):
        with self.lock:
            if self.pending and name == self.pending[0] and time.monotonic() <= self.pending[1]:
                self.pending = None
                return True
        return False


def serve(handler,environment,emit,stopping,disguise=None, stock_print=None):
    key=handler.headers.get('Sec-WebSocket-Key','')
    try:
        if handler.headers.get('Sec-WebSocket-Version')!='13' or len(base64.b64decode(key,validate=True))!=16:
            raise ValueError()
    except ValueError:
        handler.send_error(400);return
    process=websocket(environment)
    done=threading.Event();lock=threading.Lock();receiver=None;pending={}
    host = handler.headers.get('Host')
    origin = handler.headers.get('Origin')
    lookup = StockMetadataLookup(stock_print) if stock_print and host and origin in (
        f'http://{host}', f'https://{host}') else None
    try:
        if not select.select([process.stdout],[],[],8)[0]: raise TimeoutError()
        hello=json.loads(process.stdout.readline(MAX_MESSAGE+1))
        if hello!={'connected':True}: raise ValueError()
        handler.send_response(101)
        handler.send_header('Upgrade','websocket');handler.send_header('Connection','Upgrade')
        handler.send_header('Sec-WebSocket-Accept',base64.b64encode(hashlib.sha1((key+'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode())
        handler.end_headers();handler.wfile.flush()
        handler.connection.settimeout(5)
        emit({'source':'klipper','event_type':'http.request','action':'GET','outcome':'observed',
              'simulation':True,'metadata':{'route':'/websocket','status':101}})
        def receive():
            try:
                while not done.is_set() and not stopping.is_set():
                    line=process.stdout.readline(MAX_MESSAGE*6+1)
                    if not line or len(line)>MAX_MESSAGE*6: break
                    message=json.loads(line)['message']
                    if disguise is not None: message=disguise.rpc_response(message,pending)
                    if lookup is not None: lookup.observe(message)
                    write_frame(handler.connection,lock,1,message.encode())
            except Exception: pass
            finally:
                done.set()
                try: handler.connection.shutdown(2)
                except OSError: pass
        receiver=threading.Thread(target=receive,daemon=True);receiver.start()
        fragmented=bytearray();in_fragment=False
        while not done.is_set() and not stopping.is_set():
            # A timeout while a frame is partial closes the stream, avoiding parser desynchronization.
            if not select.select([handler.connection],[],[],.5)[0]: continue
            final,opcode,payload=read_frame(handler.rfile)
            if opcode==8:
                write_frame(handler.connection,lock,8,payload);break
            if opcode==9:
                write_frame(handler.connection,lock,10,payload);continue
            if opcode==10: continue
            if opcode==1:
                if in_fragment: raise ValueError('Nested text frame')
                fragmented=bytearray(payload);in_fragment=not final
            else:
                if not in_fragment: raise ValueError('Unexpected continuation')
                fragmented.extend(payload)
            if len(fragmented)>MAX_MESSAGE: raise ValueError('Message limit')
            if not final: continue
            in_fragment=False;message=fragmented.decode('utf-8')
            response = check_message(message, emit, lookup.consume if lookup else None,
                                     same_origin_browser=lookup is not None)
            if response is not None:
                write_frame(handler.connection, lock, 1, json.dumps(response).encode())
                continue
            if disguise is not None: message=disguise.rpc_request(message,pending)
            process.stdin.write(json.dumps({'message':message}, ensure_ascii=False).encode()+b'\n');process.stdin.flush()
    except Exception:
        if not receiver:
            try: handler.send_error(502,'Native WebSocket unavailable')
            except OSError: pass
    finally:
        done.set()
        if process.poll() is None: process.terminate()
        try: process.wait(timeout=3)
        except Exception: process.kill();process.wait(timeout=3)
        for stream in (process.stdin,process.stdout): stream.close()
        if receiver: receiver.join(3)
        handler.close_connection=True
