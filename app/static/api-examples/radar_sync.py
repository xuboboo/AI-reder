"""Read-only Radar sync. Python 3.10+, standard library only.

Set RADAR_BASE and RADAR_API_KEY. Run --help for tasks and filters.
Event writes and their consumed cursor are committed atomically to SQLite.
"""
import argparse
import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


def request_json(base, key, path, params):
    url = base.rstrip('/') + '/api/v1/open/' + path + '?' + urlencode(params, doseq=True)
    for attempt in range(4):
        try:
            with urlopen(Request(url, headers={'X-API-Key':key, 'Accept':'application/json'}), timeout=45) as r:
                return json.load(r)
        except HTTPError as exc:
            if exc.code not in (429, 500, 502, 503, 504) or attempt == 3:
                raise RuntimeError(f'HTTP {exc.code}: {exc.read().decode("utf-8",errors="replace")}') from None
            delay = exc.headers.get('Retry-After', '')
            time.sleep(max(1, int(delay)) if delay.isdigit() else 2 ** attempt)
        except (URLError, TimeoutError):
            if attempt == 3:
                raise RuntimeError('Network unavailable after four attempts; checkpoint preserved') from None
            time.sleep(2 ** attempt)


def sync_events(base, key, path, params, state, reset=False, fetch=request_json):
    # A different Key can mean a different workspace. Never reuse its private
    # targeted-stream cursor merely because the URL and filters are the same.
    identity=json.dumps({'base':base.rstrip('/'),'path':path,'params':params,
        'key_fingerprint':hashlib.sha256(key.encode()).hexdigest()[:16]},sort_keys=True)
    stream=hashlib.sha256(identity.encode()).hexdigest()
    with sqlite3.connect(state) as db:
        db.execute('CREATE TABLE IF NOT EXISTS checkpoints (stream TEXT PRIMARY KEY, identity TEXT NOT NULL, cursor TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS events (stream TEXT NOT NULL, id TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(stream,id))')
        if reset:
            db.execute('DELETE FROM checkpoints WHERE stream=?',(stream,))
            db.commit()
        row=db.execute('SELECT cursor FROM checkpoints WHERE stream=?',(stream,)).fetchone()
        cursor=row[0] if row else 'start'
        received=inserted=pages=0
        while True:
            page=fetch(base,key,path,{**params,'cursor':cursor,'limit':500})
            resume=page.get('resume_cursor')
            if not resume or (page['has_more'] and resume==cursor):
                raise RuntimeError('Server lacks a progressing resume_cursor; update the API before syncing')
            # A durable checkpoint must never outrun committed event processing.
            # Replace this transaction with your own database transaction when integrating.
            with db:
                for event in page['items']:
                    cur=db.execute('INSERT OR IGNORE INTO events VALUES (?,?,?)',
                        (stream,event['id'],json.dumps(event,ensure_ascii=False)))
                    inserted+=cur.rowcount
                db.execute('INSERT OR REPLACE INTO checkpoints VALUES (?,?,?)',(stream,identity,resume))
            received+=len(page['items']); pages+=1; cursor=resume
            if not page['has_more']:
                return {'stream':stream,'received':received,'inserted':inserted,'pages':pages,'cursor':cursor,'state':str(state)}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode',required=True,choices=['targeted-current','targeted-updates','source-updates','discoveries','changes'],help='changes combines new discoveries and version updates across all sources')
    parser.add_argument('--source',default='all',choices=['all','tencent','qihoo360','lenovo'])
    parser.add_argument('--entry-id',action='append',default=[],help='Repeat for up to 100 targeted entry UUIDs')
    parser.add_argument('--since',help='Fixed RFC3339 lower bound; part of stream identity')
    parser.add_argument('--until',help='Exclusive RFC3339 upper bound; part of stream identity')
    parser.add_argument('--state',default='radar-sync.sqlite3')
    parser.add_argument('--output',default='targeted-current.json')
    parser.add_argument('--reset',action='store_true',help='Replay this stream from start, retaining deduplicated events')
    args=parser.parse_args()
    base=os.environ.get('RADAR_BASE','http://127.0.0.1:8000/soft').rstrip('/')
    key=os.environ.get('RADAR_API_KEY','')
    u=urlsplit(base)
    if not key or u.scheme not in ('http','https') or not u.netloc or u.query or u.fragment or u.username:
        parser.error('Set RADAR_API_KEY and RADAR_BASE (HTTP/HTTPS URL with application prefix and without credentials)')
    if len(args.entry_id)>100 or (args.entry_id and args.mode not in ('targeted-current','targeted-updates')):
        parser.error('--entry-id is only for targeted modes, at most 100 values')
    if args.mode=='targeted-current' and (args.source!='all' or args.since or args.until):
        parser.error('targeted-current supports entry IDs; source/time filters apply to event modes')
    params={}
    if args.entry_id: params['entry_ids']=sorted(set(args.entry_id))
    if args.source!='all': params['source']=args.source
    if args.since: params['since']=args.since
    if args.until: params['until']=args.until
    if args.mode=='targeted-current':
        rows=[]; offset=0
        while True:
            page=request_json(base,key,'targeted/software',{**params,'limit':500,'offset':offset})
            rows.extend(page['items'])
            if not page['has_more']: break
            if not page['items']: raise RuntimeError('Empty page with has_more=true')
            offset+=len(page['items'])
        output=Path(args.output)
        temporary=output.with_name(output.name+'.tmp')
        temporary.write_text(json.dumps(rows,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
        temporary.replace(output)
        print(json.dumps({'entries':len(rows),'output':str(output)},ensure_ascii=False))
    else:
        if args.mode=='changes':
            params['event_types']=['store_first_seen','store_version_changed']
        else:
            params['event_type']='store_first_seen' if args.mode=='discoveries' else 'store_version_changed'
        path='targeted/updates' if args.mode=='targeted-updates' else 'events'
        print(json.dumps(sync_events(base,key,path,params,args.state,args.reset),ensure_ascii=False))


if __name__=='__main__':
    main()
