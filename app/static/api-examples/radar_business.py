"""Standard-library client for the complete Radar business API.

Set RADAR_BASE/RADAR_API_KEY. Writes are never automatically retried.
"""
import argparse
import json
import mimetypes
import os
import secrets
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit,unquote
from urllib.request import Request,build_opener,HTTPRedirectHandler


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None


def call(base,key,method,path,payload=None,upload=None):
    if not path.startswith(('/api/v1/open/business/','/api/v1/open/capabilities')) or '..' in unquote(urlsplit(path).path).split('/'):
        raise ValueError('Use an /api/v1/open/business/... path or /api/v1/open/capabilities')
    headers={'X-API-Key':key,'Accept':'application/json'}
    body=None
    if payload is not None:
        body=json.dumps(payload,ensure_ascii=False).encode();headers['Content-Type']='application/json'
    if upload:
        file=Path(upload)
        if file.stat().st_size>100*1024*1024: raise ValueError('Example client upload limit: 100 MiB; server limits also apply')
        boundary='radar-'+secrets.token_hex(16)
        filename=file.name.replace('"','').replace('\r','').replace('\n','')
        body=(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\nContent-Type: {mimetypes.guess_type(file.name)[0] or "application/octet-stream"}\r\n\r\n'.encode()+file.read_bytes()+f'\r\n--{boundary}--\r\n'.encode())
        headers['Content-Type']='multipart/form-data; boundary='+boundary
    request=Request(base.rstrip('/')+path,data=body,headers=headers,method=method)
    try:
        with build_opener(NoRedirect).open(request,timeout=60) as response:
            content=response.read();kind=response.headers.get('Content-Type','')
            return response.status,(json.loads(content) if content and 'application/json' in kind else content)
    except HTTPError as error:
        text=error.read().decode('utf-8',errors='replace')
        raise RuntimeError(f'HTTP {error.code}; request_id={error.headers.get("X-Request-ID")}; retry_after={error.headers.get("Retry-After")}; {text}') from None


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('method',choices=['GET','POST','PATCH','PUT','DELETE'])
    parser.add_argument('path',help='Full API path; query parameters may be included')
    parser.add_argument('--json-file',help='UTF-8 JSON request body')
    parser.add_argument('--upload',help='Multipart file field for library imports')
    parser.add_argument('--output',help='Save JSON or binary response to this file')
    parser.add_argument('--poll',action='store_true',help='GET a task/search/import detail until terminal, for at most 5 minutes')
    args=parser.parse_args()
    base=os.environ.get('RADAR_BASE','http://127.0.0.1:8000/soft').rstrip('/')
    key=os.environ.get('RADAR_API_KEY','')
    url=urlsplit(base)
    if not key or url.scheme not in ('http','https') or not url.netloc or url.query or url.fragment or url.username:
        parser.error('Set RADAR_API_KEY and RADAR_BASE URL including its application prefix')
    if args.json_file and args.upload: parser.error('Choose JSON or multipart upload')
    if args.poll and args.method!='GET': parser.error('--poll supports GET only')
    payload=json.loads(Path(args.json_file).read_text(encoding='utf-8-sig')) if args.json_file else None
    deadline=time.monotonic()+300
    while True:
        status,body=call(base,key,args.method,args.path,payload,args.upload)
        if args.output:
            Path(args.output).write_bytes(json.dumps(body,ensure_ascii=False,indent=2).encode() if isinstance(body,(dict,list)) else body)
            print(json.dumps({'status':status,'output':args.output}))
        elif isinstance(body,(dict,list)):
            print(json.dumps(body,ensure_ascii=False,indent=2))
        else:
            print(body.decode('utf-8',errors='replace'))
        if not args.poll: break
        if not isinstance(body,dict) or 'status' not in body: parser.error('--poll requires a task/search/import detail object with status')
        if body['status'] in {'failed','canceled','partial'}:
            raise RuntimeError('Async operation ended with status '+body['status']+'; inspect the printed result')
        if body['status'] in {'succeeded','completed'}: break
        if body['status'] not in {'queued','dispatched','running','retry','processing'}:
            parser.error('--poll requires a task/search/import status')
        if time.monotonic()>=deadline: raise RuntimeError('Polling timed out; the server task may still be running; keep its ID')
        time.sleep(5)


if __name__=='__main__':
    main()
