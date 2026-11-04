"""Actual PostgreSQL + two-worker HTTP + Nginx verification, using disposable data.

Build the current Dockerfile first, then run with --workbook PATH. No production
database, .env, existing containers or host service ports are used. --keep leaves
the isolated stack available for browser QA; --cleanup removes that named stack.
Generated test credentials stay in an ignored output file, never in the report.
"""
from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import time
from uuid import uuid4

import httpx
from openpyxl import Workbook

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.services.yingyongbao_daily import HEADERS, parse_daily_workbook
from app.services.yingyongbao_page_types import page_type_for
from scripts.verify_yingyongbao_discoveries import verify_discoveries
from scripts.verify_yingyongbao_discovery_report import verify_discovery_report


def docker(*args, env=None, stdin=None, check=True, timeout=180):
    result = subprocess.run(['docker', *args], input=stdin, text=True, encoding='utf-8',
        errors='replace', capture_output=True, cwd=ROOT,
        env={**os.environ, **(env or {})}, timeout=timeout)
    if check and result.returncode:
        diagnostic = result.stderr[-2500:]
        for value in (env or {}).values():
            diagnostic = diagnostic.replace(value, '<test-environment>')
        raise RuntimeError(f'Docker {args[0]} exit {result.returncode}: {diagnostic}')
    return result


def cleanup(manifest):
    for name in reversed(manifest['containers']):
        if not name.startswith(manifest['prefix'] + '-'):
            raise ValueError('Refusing to remove a container outside this audit')
        label = docker('inspect', '--format', '{{index .Config.Labels "radar.runtime.audit"}}', name, check=False)
        if label.returncode == 0 and label.stdout.strip() == manifest['prefix']:
            docker('rm', '--force', '--volumes', name)
    for name in manifest.get('volumes', []):
        if name != manifest['prefix'] + '-data':
            raise ValueError('Refusing to remove a volume outside this audit')
        label = docker('volume','inspect','--format','{{index .Labels "radar.runtime.audit"}}',name,check=False)
        if label.returncode == 0 and label.stdout.strip() == manifest['prefix']:
            docker('volume','rm',name)
    docker('network', 'rm', manifest['network'], check=False)


def workbook(day, *, version='2.0', failed=False, salt=''):
    book = Workbook()
    summary = book.active
    summary.title = '核对汇总'
    summary.append([f'核对（{day:%Y.%m.%d} 08:00-08:30）{salt}'])
    summary.append(['核对基准日期', day.strftime('%Y.%m.%d')])
    sheet = book.create_sheet('全部核对结果')
    sheet.append(list(HEADERS))
    rows = [
        ('1', '测试应用', 'com.audit.first', '测试应用', version, '1.0', '今日有更新/升级'),
        ('2', '测试应用', 'com.audit.first', '测试应用', version, '1.0', '今日有更新/升级'),
        ('3', '构建号测试', 'com.audit.build', '构建号测试', ' Ｖ１.２.３(456) ', '1.2.3(456)', '今日有更新/升级'),
        ('4', '门店会员管理表', 'com.audit.ambiguous', '药帮忙', '2.0', '1.0', '今日有更新/升级'),
        ('5', '无变化测试', 'com.audit.same', '无变化测试', '1.0', '1.0', '无更新（记录版本号）'),
        ('6', '失败测试', 'com.audit.failed', '失败测试', None, '1.0', '抓取失败(待重跑)'),
        ('7', '下架测试', 'com.audit.gone', '下架测试', None, '1.0', '应用宝未收录/已下架'),
    ]
    for hid, name, package, app_name, current, old, status in rows:
        if failed and package == 'com.audit.first':
            current, status = None, '抓取失败(待重跑)'
        sheet.append([hid, name, package, f'https://sj.qq.com/appdetail/{package}', app_name,
                      current, old, day.strftime('%Y.%m.%d'), status])
    output = io.BytesIO()
    book.save(output)
    book.close()
    return output.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', default='ai-reader:runtime-audit-20261102')
    parser.add_argument('--workbook', type=Path)
    parser.add_argument('--legacy-workbook', type=Path)
    parser.add_argument('--discovery-workbook', type=Path, help='Original operator Android discovery report for full HTTP reconciliation')
    parser.add_argument('--followup-workbook', type=Path, action='append', help='Actual subsequent complete export; repeat in chronological order')
    parser.add_argument('--legacy-image', default='ai-reader:page-types-20261102')
    parser.add_argument('--keep', action='store_true')
    parser.add_argument('--cleanup', type=Path)
    args = parser.parse_args()
    if args.cleanup:
        cleanup(json.loads(args.cleanup.read_text(encoding='utf-8')))
        return 0
    prefix = 'radar-runtime-' + uuid4().hex[:10]
    output = ROOT / 'outputs' / 'runtime' / prefix
    output.mkdir(parents=True)
    manifest = {'prefix': prefix, 'network': prefix+'-net', 'containers': [], 'volumes': [], 'output': str(output)}
    checks = []
    report = {'status': 'running', 'checks': checks, 'production_writes': False}
    def save():
        (output/'summary.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
        (output/'manifest.json').write_text(json.dumps(manifest,indent=2),encoding='utf-8')
    def expect(name, condition, **detail):
        checks.append({'name':name,'passed':bool(condition),**detail})
        print(('PASS ' if condition else 'FAIL ')+name,flush=True)
        save()
    def run_container(name, image, *command, environment=None, options=(), frontend=False):
        if name not in manifest['containers']:
            manifest['containers'].append(name)
        save()
        env_args = [arg for key in (environment or {}) for arg in ('--env', key)]
        docker('create','--name',name,'--network','bridge' if frontend else manifest['network'],
            '--label','radar.runtime.audit='+prefix,*options,*env_args,image,*command,env=environment)
        if frontend:
            docker('network','connect',manifest['network'],name)
        docker('start',name)
    def sql(statement):
        return docker('exec','--interactive',prefix+'-db','psql','-U','audit','-d','audit',
                      '-v','ON_ERROR_STOP=1','-At',stdin=statement).stdout.strip()
    credentials = {'email':'owner@runtime.example.com','password':secrets.token_urlsafe(28)}
    try:
        docker('network','create','--internal','--label','radar.runtime.audit='+prefix,manifest['network'])
        pg = {'POSTGRES_USER':'audit','POSTGRES_DB':'audit','POSTGRES_PASSWORD':secrets.token_urlsafe(32)}
        run_container(prefix+'-db','pgvector/pgvector:pg16',environment=pg)
        for _ in range(60):
            if docker('exec',prefix+'-db','pg_isready','-U','audit','-d','audit',check=False).returncode == 0:
                break
            time.sleep(.5)
        else:
            raise RuntimeError('Disposable PostgreSQL did not start')
        app_env = {
            'DATABASE_URL':f"postgresql+asyncpg://audit:{pg['POSTGRES_PASSWORD']}@{prefix}-db:5432/audit",
            'APP_SECRET_KEY':secrets.token_urlsafe(48),'FIELD_ENCRYPTION_KEY':secrets.token_urlsafe(48),
            'BOOTSTRAP_ADMIN_EMAIL':credentials['email'],'BOOTSTRAP_ADMIN_PASSWORD':credentials['password'],
            'BOOTSTRAP_WORKSPACE_SLUG':'runtime-audit','ENVIRONMENT':'development','COOKIE_SECURE':'false',
            'TENCENT_ENABLED':'false','QIHOO360_ENABLED':'false','LENOVO_ENABLED':'false',
            'YINGYONGBAO_ENABLED':'false','NOTIFICATIONS_ENABLED':'false',
            'TENCENT_VERSION_DECISION_MODE':'strict','API_DOCS_ENABLED':'true',
        }
        manifest['volumes'].append(prefix+'-data')
        docker('volume','create','--label','radar.runtime.audit='+prefix,prefix+'-data')
        save()
        def legacy_import(content, *, migrate=False):
            encoded=base64.b64encode(content).decode()
            code="""
import asyncio,base64,json
from pathlib import Path
from app.config import get_settings
from app.db import SessionLocal,engine
from app.services.yingyongbao_daily import parse_daily_workbook,archive_daily_workbook,import_daily_workbook
"""
            if migrate:
                code+="from alembic import command\nfrom alembic.config import Config\ncommand.upgrade(Config('alembic.ini'),'head')\n"
            code+=f"content=base64.b64decode({encoded!r})\n"
            code+="""
async def main():
    workbook=parse_daily_workbook(content)
    archive_daily_workbook(Path(get_settings().import_dir)/'yingyongbao',workbook,content)
    async with SessionLocal.begin() as session:
        batch,_=await import_daily_workbook(session,workbook,'legacy-before-correction.xlsx')
        result={'import_id':batch.id,'summary':batch.summary}
    await engine.dispose()
    print(json.dumps(result))
asyncio.run(main())
"""
            result=docker('run','--rm','--network',manifest['network'],'--label','radar.runtime.audit='+prefix,
                '--mount',f'type=volume,source={prefix}-data,target=/app/data','-i',
                *[arg for key in app_env for arg in ('--env',key)],args.legacy_image,'python','-',
                env=app_env,stdin=code,timeout=360)
            return json.loads(result.stdout.strip().splitlines()[-1])
        if args.legacy_workbook:
            print('Create revision 0025 schema and populated legacy snapshot before upgrade',flush=True)
            actual_date=parse_daily_workbook(args.workbook.read_bytes()).checked_at.date()
            baseline=legacy_import(workbook(actual_date-timedelta(days=6)),migrate=True)
            expect('legacy_schema_contains_existing_data',int(sql('select count(*) from yingyongbao_checks;'))==7)
            expect('old_revision_is_0025',sql('select version_num from alembic_version;')=='20261030_0025')
        run_container(prefix+'-api',args.image,'sh','-c',
            'alembic upgrade head && uvicorn app.entrypoint:app --host 0.0.0.0 --port 8000 --workers 2',environment=app_env,
            options=('--mount',f'type=volume,source={prefix}-data,target=/app/data'))
        locations=(ROOT/'deploy/nginx-soft.conf').read_text(encoding='utf-8').replace(
            'http://127.0.0.1:8000',f'http://{prefix}-api:8000')
        (output/'soft-locations.conf').write_text(locations,encoding='utf-8')
        config="events {}\nhttp { server { listen 80; add_header Content-Security-Policy \"default-src 'none'\" always; include /audit/soft-locations.conf; } }\n"
        (output/'nginx.conf').write_text(config,encoding='utf-8')
        run_container(prefix+'-proxy','nginx:alpine','nginx','-g','daemon off;',frontend=True,options=(
            '--publish','127.0.0.1::80','--mount',f'type=bind,source={output},target=/audit,readonly',
            '--mount',f'type=bind,source={output / "nginx.conf"},target=/etc/nginx/nginx.conf,readonly'))
        port=json.loads(docker('inspect','--format','{{json .NetworkSettings.Ports}}',prefix+'-proxy').stdout)['80/tcp'][0]['HostPort']
        base='http://127.0.0.1:'+port
        manifest['base_url']=base
        (output/'runtime-private.json').write_text(json.dumps(credentials),encoding='utf-8')
        save()
        print('Runtime HTTP '+base+'/soft/',flush=True)
        with httpx.Client(trust_env=False,base_url=base,timeout=180,follow_redirects=False) as owner:
            for _ in range(120):
                try:
                    if owner.get('/soft/login').status_code==200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(.5)
            else:
                raise RuntimeError('Two-worker HTTP service did not start')
            expect('nginx_config_valid',docker('exec',prefix+'-proxy','nginx','-t',check=False).returncode==0)
            guide=owner.get('/soft/static/YINGYONGBAO_PAGE_TYPES_DEPLOY.md')
            expect('page_type_deployment_guide_is_shipped',guide.status_code==200
                and 'rows=52918' in guide.text and '20261104_0028' in guide.text)
            expect('runtime_non_root',docker('exec',prefix+'-api','id','-u').stdout.strip()=='10001')
            hash_code="import pathlib,hashlib,json; root=pathlib.Path('/app/app'); print(json.dumps({p.relative_to(root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob('*') if p.is_file() and '__pycache__' not in p.parts and p.suffix not in {'.pyc','.pyo'}}))"
            image_files=json.loads(docker('exec',prefix+'-api','python','-c',hash_code).stdout)
            app_root=ROOT/'app'
            source_files={p.relative_to(app_root).as_posix():hashlib.sha256(p.read_bytes()).hexdigest()
                for p in app_root.rglob('*') if p.is_file() and '__pycache__' not in p.parts and p.suffix not in {'.pyc','.pyo'}}
            expect('runtime_image_matches_current_app_source',image_files==source_files,files=len(source_files))
            report['image_id']=docker('inspect','--format','{{.Image}}',prefix+'-api').stdout.strip()
            expect('database_postgresql16','PostgreSQL 16' in sql('select version();'))
            if args.legacy_workbook:
                expect('upgrade_to_current_head_preserves_legacy_rows',sql('select version_num from alembic_version;')=='20261104_0028'
                    and int(sql('select count(*) from yingyongbao_checks where page_type is null;'))==7)
            response=owner.post('/soft/api/v1/auth/login',json=credentials)
            expect('real_http_login',response.status_code==200,status=response.status_code)
            response.raise_for_status()
            csrf={'X-CSRF-Token':response.json()['csrf_token']}
            expect('session_cookie_prefix',all(cookie.path=='/soft' for cookie in owner.cookies.jar))
            expect('open_api_rejects_session_cookie',owner.get('/soft/api/v1/open/yingyongbao').status_code==401)
            keys=owner.post('/soft/api/v1/api-keys',headers=csrf,json={'name':'Runtime read only','scope':'catalog:read','rate_limit_per_hour':10000})
            keys.raise_for_status()
            key=keys.json()
            read_headers={'X-API-Key':key['key']}
            def get(params=None):
                r=owner.get('/soft/api/v1/open/yingyongbao',headers=read_headers,params=params)
                r.raise_for_status()
                return r.json()
            def upload(content,name='audit.xlsx',client=owner,headers=csrf):
                return client.post('/soft/api/v1/yingyongbao/imports',headers=headers,
                    files={'file':(name,content,'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')})
            actual=args.workbook.read_bytes() if args.workbook else None
            actual_parsed=parse_daily_workbook(actual) if actual else None
            day=(actual_parsed.checked_at if actual_parsed else datetime.now()).date()-timedelta(days=5)
            payload=workbook(day)
            (output/'browser-import.xlsx').write_bytes(payload)
            expect('upload_requires_csrf',upload(payload,headers={}).status_code==403)
            expect('read_key_cannot_import',upload(payload,headers=read_headers).status_code==403)
            viewer_password=secrets.token_urlsafe(24)
            viewer=owner.post('/soft/api/v1/team',headers=csrf,json={'email':'viewer@runtime.example.com',
                'display_name':'Runtime viewer','password':viewer_password,'role':'viewer'})
            viewer.raise_for_status()
            with httpx.Client(trust_env=False,base_url=base,timeout=30) as viewer_client:
                logged=viewer_client.post('/soft/api/v1/auth/login',json={'email':'viewer@runtime.example.com','password':viewer_password})
                logged.raise_for_status()
                expect('viewer_cannot_import',upload(payload,client=viewer_client,
                    headers={'X-CSRF-Token':logged.json()['csrf_token']}).status_code==403)
            tenant_password=secrets.token_urlsafe(24)
            tenant_seed="""
import asyncio,os
from app.db import SessionLocal,engine
from app.models import Workspace,User,UserRole
from app.security import hash_password
async def main():
    async with SessionLocal() as session:
        workspace=Workspace(name='Isolated second tenant',slug='runtime-second-tenant')
        session.add(workspace); await session.flush()
        session.add(User(workspace_id=workspace.id,email='tenant@runtime.example.com',display_name='Tenant owner',
            password_hash=hash_password(os.environ['RUNTIME_TENANT_PASSWORD']),role=UserRole.OWNER))
        await session.commit()
    await engine.dispose()
asyncio.run(main())
"""
            docker('exec','--interactive','--env','RUNTIME_TENANT_PASSWORD',prefix+'-api','python','-',
                env={'RUNTIME_TENANT_PASSWORD':tenant_password},stdin=tenant_seed)
            with httpx.Client(trust_env=False,base_url=base,timeout=30) as tenant_client:
                logged=tenant_client.post('/soft/api/v1/auth/login',json={'email':'tenant@runtime.example.com','password':tenant_password})
                logged.raise_for_status()
                expect('other_workspace_owner_cannot_import_shared_catalog',upload(payload,client=tenant_client,
                    headers={'X-CSRF-Token':logged.json()['csrf_token']}).status_code==403)
            expect('invalid_workbook_rejected',upload(b'not-xlsx').status_code==400)
            with ThreadPoolExecutor(max_workers=2) as pool:
                responses=list(pool.map(lambda _: upload(payload), range(2)))
            for item in responses:
                item.raise_for_status()
            expect('concurrent_import_exactly_once',sorted(r.json()['duplicate'] for r in responses)==[False,True]
                and len({r.json()['snapshot']['id'] for r in responses})==1)
            first=get({'format':'events','limit':1})
            expect('real_page_has_next_cursor',first['has_more'] and bool(first['next_cursor']))
            second=get({'format':'events','limit':1,'cursor':first['next_cursor']})
            expect('real_pages_disjoint',len({first['items'][0]['id'],second['items'][0]['id']})==2 and not second['has_more'])
            events=get({'format':'events','limit':100})
            expect('stored_events_reconcile',events['total']==events['snapshot']['summary']['events_created']==2)
            expect('version_and_metadata_counters_reconcile',events['snapshot']['summary'].get('version_events_created')==1
                and events['snapshot']['summary'].get('metadata_events_created')==1)
            expect('same_version_is_metadata',any(i['event_type']=='store_metadata_changed' for i in events['items'])
                and not any(i['event_type']=='store_version_changed' and i['old_version']==i['new_version'] for i in events['items']))
            expect('ambiguous_mapping_not_emitted',all(i['package_name']!='com.audit.ambiguous' for i in events['items']))
            raw_checks=get({'updated_only':'false','limit':100})
            expect('raw_checks_preserve_failures_and_ambiguity',raw_checks['total']==7
                and {'failed','unavailable'}.issubset({i['status'] for i in raw_checks['items']})
                and any(i['mapping_status']=='ambiguous' for i in raw_checks['items']))
            evidence=events['evidence']
            download=owner.get(evidence['content_url'],headers=read_headers)
            expect('prefixed_evidence_download_and_digest',download.status_code==200
                and hashlib.sha256(download.content).hexdigest()==evidence['sha256'])
            for label,params in [('unknown_uuid',{'cursor':'yyb:'+str(uuid4())}),
                ('event_as_cursor',{'cursor':events['items'][0]['id']}),
                ('changed_filter',{'format':'events','cursor':first['next_cursor'],'package_name':'other'}),
                ('offset_with_cursor',{'format':'events','cursor':first['next_cursor'],'offset':1})]:
                r=owner.get('/soft/api/v1/open/yingyongbao',headers=read_headers,params=params)
                expect('reject_'+label,r.status_code==400,status=r.status_code)
            for path in ['/soft/docs','/soft/openapi.json','/soft/api/openapi.json']:
                r=owner.get(path)
                expect('public_docs_'+path,r.status_code==200)
                expect('single_csp_'+path,len(r.headers.get_list('content-security-policy'))==1)
            compressed=owner.get('/soft/api/v1/open/yingyongbao',headers={**read_headers,'Accept-Encoding':'gzip'},params={'format':'events'})
            expect('nginx_json_gzip',compressed.headers.get('content-encoding')=='gzip'
                and len(compressed.headers.get_list('content-security-policy'))==1)
            next_payload=workbook(day+timedelta(days=1),version='3.0')
            later=upload(next_payload,'later.xlsx'); later.raise_for_status()
            pinned=get({'format':'events','limit':1,'cursor':first['next_cursor']})
            expect('import_during_paging_keeps_snapshot',pinned['snapshot']['id']==first['snapshot']['id'])
            incremental=get({'format':'events','cursor':second['resume_cursor']})
            expect('incremental_next_batch',incremental['snapshot']['id']==later.json()['snapshot']['id'])
            failed=upload(workbook(day+timedelta(days=2),failed=True),'failed.xlsx'); failed.raise_for_status()
            expect('failed_check_preserves_catalog_version',sql("select version_claimed from store_listings where store_item_id='com.audit.first';")=='3.0')
            # Abort a multipart upload before the final boundary; no import may be committed.
            count_before=sql('select count(*) from yingyongbao_imports;')
            cookie='; '.join(f'{c.name}={c.value}' for c in owner.cookies.jar)
            partial=b'--audit-boundary\r\nContent-Disposition: form-data; name="file"; filename="aborted.xlsx"\r\n\r\npartial'
            request=(f'POST /soft/api/v1/yingyongbao/imports HTTP/1.1\r\nHost: 127.0.0.1\r\nCookie: {cookie}\r\nX-CSRF-Token: {csrf["X-CSRF-Token"]}\r\nContent-Type: multipart/form-data; boundary=audit-boundary\r\nContent-Length: 4096\r\n\r\n').encode()+partial
            with socket.create_connection(('127.0.0.1',int(port)),timeout=5) as sock:
                sock.sendall(request)
            time.sleep(.5)
            expect('aborted_upload_has_no_database_commit',sql('select count(*) from yingyongbao_imports;')==count_before)
            archive_payload=workbook(day+timedelta(days=3),version='4.0',salt='archive-failure')
            docker('exec','--user','0',prefix+'-api','chmod','0555','/app/data/imports/yingyongbao')
            try:
                rejected=upload(archive_payload,'archive-failure.xlsx')
                expect('archive_failure_is_reported_without_commit',rejected.status_code==500
                    and sql('select count(*) from yingyongbao_imports;')==count_before)
            finally:
                docker('exec','--user','0',prefix+'-api','chmod','0755','/app/data/imports/yingyongbao')
            recovered=upload(archive_payload,'archive-failure.xlsx'); recovered.raise_for_status()
            expect('archive_failure_can_be_retried',not recovered.json()['duplicate'])
            counts_sql="select json_build_object('imports',(select count(*) from yingyongbao_imports),'checks',(select count(*) from yingyongbao_checks),'events',(select count(*) from discovery_events),'listings',(select count(*) from store_listings));"
            before_transaction=sql(counts_sql)
            sql("CREATE FUNCTION audit_reject_check() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'injected transaction failure'; END; $$; CREATE TRIGGER audit_reject_check BEFORE INSERT ON yingyongbao_checks FOR EACH ROW EXECUTE FUNCTION audit_reject_check();")
            transaction_payload=workbook(day+timedelta(days=4),version='5.0',salt='transaction-failure')
            try:
                rejected=upload(transaction_payload,'transaction-failure.xlsx')
                expect('database_failure_rolls_back_complete_import',rejected.status_code==500
                    and sql(counts_sql)==before_transaction)
            finally:
                sql('DROP TRIGGER audit_reject_check ON yingyongbao_checks; DROP FUNCTION audit_reject_check();')
            recovered=upload(transaction_payload,'transaction-failure.xlsx'); recovered.raise_for_status()
            expect('database_failure_retry_commits_once',not recovered.json()['duplicate']
                and upload(transaction_payload,'transaction-failure.xlsx').json()['duplicate'])
            if actual:
                previous=None
                if args.legacy_workbook:
                    print('Seed original wrong-ID daily workbook through the previous release',flush=True)
                    previous=legacy_import(args.legacy_workbook.read_bytes())
                    old_event_ids=set(json.loads(sql("select coalesce(json_agg(id),'[]'::json) from discovery_events where manual_import_id='"+previous['import_id']+"';")))
                    (output/'legacy-import.json').write_text(json.dumps(previous,ensure_ascii=False,indent=2),encoding='utf-8')
                    stale=owner.get('/soft/api/v1/open/yingyongbao',headers=read_headers,params={'import_id':previous['import_id']})
                    expect('known_wrong_mapping_is_excluded_before_correction',stale.status_code==200 and (stale.json().get('mapping_warnings') or {}).get('invalid_pairs_excluded',0)>0)
                    preview=docker('exec',prefix+'-api','python','-m','app.services.yingyongbao_reconcile')
                    expect('deployment_preview_is_read_only',json.loads(preview.stdout)['database_written'] is False)
                print(f'Import actual workbook: {len(actual_parsed.rows)} rows',flush=True)
                started=time.perf_counter()
                if previous:
                    applied=docker('exec',prefix+'-api','python','-m','app.services.yingyongbao_reconcile','--apply',timeout=360)
                    applied_data=json.loads(applied.stdout)
                    expect('deployment_cli_apply_commits_correction',applied_data['status']=='passed' and not applied_data['duplicate'])
                    result=upload(actual,'source-workbook.xlsx')
                else:
                    result=upload(actual,'source-workbook.xlsx')
                expect('actual_workbook_import_http',result.status_code==200,status=result.status_code,seconds=round(time.perf_counter()-started,3))
                result.raise_for_status()
                imported=result.json()['snapshot']
                expected_update_times={(r['huajun_id'],r['package_name']):r['upstream_updated_on'] for r in actual_parsed.rows}
                expect('actual_workbook_row_count',imported['summary']['rows']==len(actual_parsed.rows))
                large_events=get({'format':'events','limit':2000})
                expect('actual_events_reconcile',large_events['total']==imported['summary']['events_created']+imported['summary'].get('events_reused',0))
                if previous:
                    reused=[e for e in large_events['items'] if e.get('mapping_correction')]
                    expect('same_day_original_event_ids_are_reused',len(reused)==imported['summary']['events_reused']>0
                        and {e['id'] for e in reused}.issubset(old_event_ids)
                        and all(e['event_import_id']==previous['import_id'] for e in reused))
                    expect('correction_does_not_duplicate_version_facts',int(sql("select count(*) from discovery_events where manual_import_id in ('"+
                        previous['import_id']+"','"+imported['id']+"');"))==len(old_event_ids)+imported['summary']['events_created'])
                    stale=owner.get('/soft/api/v1/open/yingyongbao',headers=read_headers,params={'import_id':previous['import_id']})
                    expect('superseded_import_returns_revision_conflict',stale.status_code==409
                        and stale.json()['detail']['code']=='mapping_revision_changed')
                    repeated_cli=docker('exec',prefix+'-api','python','-m','app.services.yingyongbao_reconcile','--apply',timeout=360)
                    expect('deployment_cli_retry_is_idempotent',json.loads(repeated_cli.stdout)['duplicate'])
                expect('actual_no_false_version_events',all(i['event_type']!='store_version_changed' or i['old_version']!=i['new_version'] for i in large_events['items']))
                expect('actual_evidence_is_non_null',all(i['evidence_id']==imported['id'] for i in large_events['items']))
                expect('actual_event_update_times_match_workbook',all('upstream_updated_on' in i
                    and i['upstream_updated_on']==expected_update_times[(i['huajun_id'],i['package_name'])]
                    for i in large_events['items']))
                expect('actual_event_page_types_match_reference',all(
                    item['page_type']==page_type_for(item['huajun_id'])
                    and item['huajun_mappings']==item['listing']['huajun_mappings']
                    and [m['huajun_id'] for m in item['huajun_mappings']]==item['huajun_ids']
                    and all(m['page_type']==page_type_for(m['huajun_id']) for m in item['huajun_mappings'])
                    for item in large_events['items']))
                legacy_counts=sql(counts_sql)
                # Simulate the pre-release metadata without reimporting the
                # workbook or changing any IDs/versions/events in this test DB.
                sql("UPDATE store_listings SET raw_metadata=jsonb_set(raw_metadata::jsonb,'{huajun_mappings}',"
                    "COALESCE((SELECT jsonb_agg(value || '{\"page_type\":\"未注明\"}'::jsonb) "
                    "FROM jsonb_array_elements(raw_metadata::jsonb->'huajun_mappings') AS elems(value)),'[]'::jsonb))::json "
                    "WHERE source='yingyongbao' AND jsonb_typeof(raw_metadata::jsonb->'huajun_mappings')='array';")
                legacy=get({'format':'events','limit':2000})
                expect('legacy_page_types_enriched_without_reimport',
                    {x['id'] for x in legacy['items']}=={x['id'] for x in large_events['items']}
                    and sql(counts_sql)==legacy_counts
                    and any(x['page_type']!='未注明' for x in legacy['items'])
                    and all(x['page_type']==page_type_for(x['huajun_id']) for x in legacy['items']))
                expect('legacy_reads_do_not_rewrite_listing_metadata',int(sql(
                    "SELECT count(*) FROM store_listings WHERE source='yingyongbao' "
                    "AND raw_metadata->'huajun_mappings'->0->>'page_type'='未注明';"))>0)
                multi=next((item for item in large_events['items'] if len(item['huajun_ids'])>1),None)
                if multi:
                    selected=multi['huajun_ids'][-1]
                    filtered=get({'format':'events','package_name':multi['package_name'],'huajun_id':selected})
                    expect('filtered_event_keeps_selected_id_page_type',filtered['total']==1
                        and filtered['items'][0]['huajun_ids']==[selected]
                        and filtered['items'][0]['page_type']==page_type_for(selected))
                ids=set(); cursor=None; pages=0; total=None; started=time.perf_counter()
                while True:
                    params={'updated_only':'false','limit':2000}
                    if cursor:
                        params['cursor']=cursor
                    page=get(params); pages+=1; total=page['total']
                    if not all('upstream_updated_on' in item and item['upstream_updated_on']==
                        expected_update_times[(item['huajun_id'],item['package_name'])] for item in page['items']):
                        raise AssertionError('Application store update time differs from current workbook')
                    if not all(item['page_type']==page_type_for(item['huajun_id'])
                        and all(m['page_type']==page_type_for(m['huajun_id']) for m in item['huajun_mappings'])
                        for item in page['items']):
                        raise AssertionError('Raw check page types disagree with the operator reference')
                    fresh={i['id'] for i in page['items']}
                    if ids.intersection(fresh):
                        raise AssertionError('Duplicate records across actual workbook pages')
                    ids.update(fresh)
                    if not page['has_more']:
                        break
                    if not page['next_cursor'] or pages>100:
                        raise AssertionError('Actual workbook paging did not terminate')
                    cursor=page['next_cursor']
                expect('actual_full_snapshot_paging_complete',len(ids)==total==len(actual_parsed.rows),
                    rows=len(ids),pages=pages,seconds=round(time.perf_counter()-started,3))
                expect('actual_all_check_page_types_match_reference',True,rows=len(ids))
                expect('actual_all_check_update_times_match_workbook',True,rows=len(ids))
                report['actual_workbook']={'sha256':actual_parsed.sha256,'rows':total,'events':large_events['total'],
                    'summary':imported['summary']}
                repeated=upload(actual,'repeat-source.xlsx'); repeated.raise_for_status()
                expect('actual_workbook_retry_is_idempotent',repeated.json()['duplicate'] is True)
                docker('restart','--time','20',prefix+'-api')
                for _ in range(90):
                    try:
                        restarted=owner.get('/soft/api/v1/open/yingyongbao',headers=read_headers,params={'format':'events','limit':1})
                        if restarted.status_code==200:
                            break
                    except httpx.HTTPError:
                        pass
                    time.sleep(.5)
                else:
                    raise RuntimeError('API failed to recover after restart')
                expect('restart_preserves_snapshot_and_key',restarted.json()['snapshot']['id']==imported['id'])
                # Recreate, rather than merely restart, to verify archive durability.
                docker('stop','--time','20',prefix+'-api')
                docker('rm',prefix+'-api')
                run_container(prefix+'-api',args.image,'sh','-c',
                    'alembic upgrade head && uvicorn app.entrypoint:app --host 0.0.0.0 --port 8000 --workers 2',
                    environment=app_env,options=('--mount',f'type=volume,source={prefix}-data,target=/app/data'))
                docker('exec',prefix+'-proxy','nginx','-s','reload')
                for _ in range(90):
                    try:
                        recreated=owner.get('/soft/api/v1/open/yingyongbao',headers=read_headers,params={'format':'events','limit':1})
                        if recreated.status_code==200:
                            break
                    except httpx.HTTPError:
                        pass
                    time.sleep(.5)
                else:
                    raise RuntimeError('Recreated API did not become ready')
                expect('recreate_preserves_snapshot_and_key',recreated.json()['snapshot']['id']==imported['id'])
                preserved=owner.get(large_events['evidence']['content_url'],headers=read_headers)
                expect('recreate_preserves_archived_workbook',preserved.status_code==200
                    and hashlib.sha256(preserved.content).hexdigest()==actual_parsed.sha256)
                # Exercise the production guide's stdin invocation in the
                # non-root application image, with a test-only read key.
                verification=docker('exec','-i','-e','RADAR_API_KEY',prefix+'-api','python','-',
                    '--base-url','http://'+prefix+'-proxy/soft','--full-checks',
                    '--report','/app/data/artifacts/page-type-client-verification.json',
                    env={'RADAR_API_KEY':read_headers['X-API-Key']},
                    stdin=(ROOT/'scripts/verify_yingyongbao_page_types.py').read_text(encoding='utf-8'),check=False)
                (output/'page-type-client-verification.log').write_text(verification.stdout+verification.stderr,encoding='utf-8')
                if verification.returncode==0:
                    (output/'page-type-client-verification.json').write_text(verification.stdout,encoding='utf-8')
                expect('deployment_verifier_passes_via_container_stdin',verification.returncode==0,
                    exit_code=verification.returncode)
            for followup_path in args.followup_workbook or []:
                content=followup_path.read_bytes()
                parsed=parse_daily_workbook(content)
                before=json.loads(sql("select coalesce(jsonb_object_agg(store_item_id,version_claimed),'{}'::jsonb) from store_listings where source='yingyongbao';"))
                response=upload(content,followup_path.name)
                expect('pending_followup_actual_http_import',response.status_code==200,status=response.status_code)
                response.raise_for_status()
                imported_followup=response.json()
                snapshot=get({'updated_only':'false','limit':1})
                expect('pending_followup_complete_rows',snapshot['total']==len(parsed.rows))
                pending=[r for r in parsed.rows if r['status']=='pending']
                page=get({'status':'pending','limit':2000})
                expect('pending_followup_status_filter',page['total']==len(pending)
                    and all(r['status']=='pending' and r['status_text']=='本轮未覆盖(限流待补)' for r in page['items']))
                after=json.loads(sql("select coalesce(jsonb_object_agg(store_item_id,version_claimed),'{}'::jsonb) from store_listings where source='yingyongbao';"))
                expect('pending_followup_existing_versions_preserved',all(
                    after.get(r['package_name'])==before[r['package_name']] for r in pending if r['package_name'] in before))
                baseline=[r for r in parsed.rows if r['status']=='baseline']
                page=get({'status':'baseline','limit':2000})
                expect('baseline_followup_status_filter',page['total']==len(baseline)
                    and all(r['status']=='baseline' and r['status_text']=='新补核对(无昨日基线)' for r in page['items']))
                expect('baseline_followup_catalog_versions_exist',all(after.get(r['package_name']) for r in baseline if r['package_valid']))
                rows=[];cursor=None
                while True:
                    params={'updated_only':'false','limit':2000,'import_id':snapshot['snapshot']['id']}
                    if cursor:params['cursor']=cursor
                    page=get(params);rows.extend(page['items'])
                    if not page['has_more']:break
                    cursor=page['next_cursor']
                expected={(r['huajun_id'],r['package_name']):r for r in parsed.rows}
                expect('followup_all_observations_match_original_workbook',len(rows)==len(expected)
                    and len({(r['huajun_id'],r['package_name']) for r in rows})==len(expected)
                    and all(all(r[k]==expected[(r['huajun_id'],r['package_name'])][k]
                        for k in ('version','baseline_version','upstream_updated_on','status','status_text','page_type')) for r in rows))
                repeated=upload(content,'renamed-followup.xlsx')
                expect('pending_followup_idempotent',repeated.status_code==200 and repeated.json()['duplicate'])
                events=get({'format':'events','limit':2000})
                expected_packages={r['package_name'] for r in parsed.rows if r['status']=='updated' and r['package_valid']}
                expect('pending_followup_only_real_updates',not events['has_more']
                    and {r['package_name'] for r in events['items']}==expected_packages
                    and all(r['status']=='updated' for r in events['items']))
                report['followup']={'sha256':parsed.sha256,'rows':len(parsed.rows),'pending_rows':len(pending),'baseline_rows':len(baseline),
                    'events':events['total'],'summary':imported_followup}
                report.setdefault('followups',[]).append(report['followup'])
            report['discoveries']=verify_discoveries(owner=owner,base=base,prefix=prefix,output=output,csrf=csrf,
                read_headers=read_headers,viewer_password=viewer_password,tenant_password=tenant_password,expect=expect,sql=sql)
            if args.discovery_workbook:
                report['discovery_report']=verify_discovery_report(owner=owner,output=output,csrf=csrf,
                    read_headers=read_headers,expect=expect,sql=sql,workbook_path=args.discovery_workbook)
            revoked=owner.delete('/soft/api/v1/api-keys/'+key['id'],headers=csrf)
            expect('key_revocation_takes_effect',revoked.status_code==200
                and owner.get('/soft/api/v1/open/yingyongbao',headers=read_headers).status_code==401
                and owner.get('/soft/api/v1/open/yingyongbao/discoveries',headers=read_headers).status_code==401)
        report['status']='passed' if all(item['passed'] for item in checks) else 'failed'
    except Exception as exc:
        report['status']='failed'
        report['error']=type(exc).__name__+': '+str(exc)
        print('Runtime verification failed: '+report['error'],flush=True)
    finally:
        for name in manifest['containers']:
            logs=docker('logs',name,check=False)
            (output/(name+'.log')).write_text(logs.stdout+logs.stderr,encoding='utf-8')
        report['checks_passed']=sum(item['passed'] for item in checks)
        report['checks_total']=len(checks)
        save()
        if not args.keep:
            cleanup(manifest)
        print('Runtime '+report['status']+': '+str(output/'summary.json'),flush=True)
    return 0 if report['status']=='passed' else 1


if __name__=='__main__':
    raise SystemExit(main())
