"""Bounded HTTP and live WebSocket transport into the owned internal container."""
import base64
import json
import subprocess
from adapters.base_adapter import AdapterError

HTTP_HELPER = '''
import base64,json,sys,urllib.request,urllib.error
args=json.load(sys.stdin)
request=urllib.request.Request('http://127.0.0.1:7125'+args['path'],
 data=base64.b64decode(args['body']) if args['body'] is not None else None,
 headers=args['headers'],method=args['method'])
try:
 response=urllib.request.urlopen(request,timeout=args['timeout'])
except urllib.error.HTTPError as error:
 response=error
with response:
 body=response.read(2097153)
 if len(body)>2097152: raise ValueError('Response exceeds limit')
 print(json.dumps({'status':response.status,'content_type':response.headers.get('Content-Type','application/octet-stream'),
                   'body':base64.b64encode(body).decode()}))
'''

UPLOAD_HELPER = '''
import base64,http.client,json,sys,uuid
filename,size,print_flag,directory=sys.argv[1],int(sys.argv[2]),sys.argv[3],sys.argv[4]
boundary='honeyprint-'+uuid.uuid4().hex
prefix=(f'--{boundary}\\r\\nContent-Disposition: form-data; name="root"\\r\\n\\r\\ngcodes\\r\\n'
        f'--{boundary}\\r\\nContent-Disposition: form-data; name="print"\\r\\n\\r\\n{print_flag}\\r\\n'
        f'--{boundary}\\r\\nContent-Disposition: form-data; name="file"; filename="{filename}"\\r\\n'
        'Content-Type: application/octet-stream\\r\\n\\r\\n').encode()
suffix=f'\\r\\n--{boundary}--\\r\\n'.encode()
if directory:
 prefix=prefix.replace(f'--{boundary}\\r\\nContent-Disposition: form-data; name="file"'.encode(),
                       (f'--{boundary}\\r\\nContent-Disposition: form-data; name="path"\\r\\n\\r\\n{directory}\\r\\n'
                        f'--{boundary}\\r\\nContent-Disposition: form-data; name="file"').encode())
connection=http.client.HTTPConnection('127.0.0.1',7125,timeout=300)
try:
 connection.putrequest('POST','/server/files/upload')
 connection.putheader('Content-Type','multipart/form-data; boundary='+boundary)
 connection.putheader('Content-Length',str(len(prefix)+size+len(suffix)))
 connection.endheaders()
 connection.send(prefix)
 remaining=size
 while remaining:
  chunk=sys.stdin.buffer.read(min(1048576,remaining))
  if not chunk: raise ValueError('Incomplete G-code stream')
  connection.send(chunk);remaining-=len(chunk)
 connection.send(suffix)
 response=connection.getresponse()
 body=response.read(2097153)
 if len(body)>2097152: raise ValueError('Response exceeds limit')
 print(json.dumps({'status':response.status,'content_type':response.getheader('Content-Type','application/octet-stream'),
                   'body':base64.b64encode(body).decode()}))
finally:
 connection.close()
'''

WS_HELPER = '''
import asyncio,json,sys
from tornado.websocket import websocket_connect
async def main():
 ws=await websocket_connect('ws://127.0.0.1:7125/websocket',connect_timeout=5,max_message_size=1048576)
 print(json.dumps({'connected':True}),flush=True)
 async def sender():
  while True:
   line=await asyncio.to_thread(sys.stdin.buffer.readline,6291457)
   if not line or len(line)>6291456: return
   await ws.write_message(json.loads(line)['message'])
 async def receiver():
  while True:
   message=await ws.read_message()
   if message is None: return
   if not isinstance(message,str): raise ValueError('Binary RPC is unsupported')
   print(json.dumps({'message':message}),flush=True)
 tasks=[asyncio.create_task(sender()),asyncio.create_task(receiver())]
 try:
  done,pending=await asyncio.wait(tasks,return_when=asyncio.FIRST_COMPLETED)
  for task in done: task.result()
 finally:
  ws.close()
  for task in tasks: task.cancel()
asyncio.run(main())
'''


def request(environment, method, path, body=None, content_type='application/json', *, timeout=30):
    if not path.startswith('/') or '\r' in path or '\n' in path or len(path)>8192:
        raise AdapterError('Invalid native API path')
    if body is not None and len(body)>1179648:
        raise AdapterError('Native request exceeds the upload limit')
    payload=json.dumps({'method':method,'path':path,
                        'timeout':timeout,
                        'body':base64.b64encode(body).decode() if body is not None else None,
                        'headers':{'Content-Type':content_type}})
    try:
        result=subprocess.run(['docker','exec','-i',environment.name,'/opt/moonraker-env/bin/python',
                               '-c',HTTP_HELPER],input=payload,text=True,capture_output=True,
                              timeout=timeout+3,check=True)
        if len(result.stdout)>3000000: raise ValueError()
        data=json.loads(result.stdout)
        return data['status'],data['content_type'],base64.b64decode(data['body'],validate=True)
    except (OSError,subprocess.SubprocessError,ValueError,KeyError):
        raise AdapterError('Native Moonraker HTTP request failed') from None


def upload_file(environment, filename, path, print_after=False, directory=''):
    """Stream a retained G-code file to Moonraker through the owned container."""
    from pathlib import Path
    from core.gcode_files import valid_directory, valid_gcode_name
    # The shared rule excludes quotes and control characters, so the name is safe in the multipart header.
    if not valid_gcode_name(filename):
        raise AdapterError('Invalid G-code filename')
    if not valid_directory(directory):
        raise AdapterError('Invalid G-code directory')
    source=Path(path)
    try:
        with source.open('rb') as stream:
            result=subprocess.run(['docker','exec','-i',environment.name,'/opt/moonraker-env/bin/python',
                                   '-c',UPLOAD_HELPER,filename,str(source.stat().st_size),
                                   'true' if print_after else 'false',directory],stdin=stream,text=True,
                                  capture_output=True,timeout=3600,check=True)
        if len(result.stdout)>3000000: raise ValueError()
        data=json.loads(result.stdout)
        return data['status'],data['content_type'],base64.b64decode(data['body'],validate=True)
    except (OSError,subprocess.SubprocessError,ValueError,KeyError):
        raise AdapterError('Native Moonraker upload failed') from None


def websocket(environment):
    return subprocess.Popen(['docker','exec','-i',environment.name,'/opt/moonraker-env/bin/python',
                             '-u','-c',WS_HELPER],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL)
