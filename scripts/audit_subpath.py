import asyncio
import os
import secrets
import socket
import json
import re
from collections import Counter
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

# Isolated, disposable database and secrets: no live user data or workers.
with tempfile.TemporaryDirectory(prefix='radar-soft-audit-', ignore_cleanup_errors=True) as temp:
    env = {k:v for k,v in os.environ.items() if k.upper() in {'SYSTEMROOT','WINDIR','PATH','PATHEXT','TEMP','TMP','COMSPEC','USERPROFILE','LOCALAPPDATA','APPDATA'}}
    env['PYTHONPATH'] = str(Path.cwd())
    env.update({
        'DATABASE_URL': 'sqlite+aiosqlite:///' + (Path(temp) / 'audit.db').as_posix(),
        'ENVIRONMENT': 'development', 'APP_ROOT_PATH': '/soft', 'TRUSTED_HOSTS': '["127.0.0.1","localhost"]',
        'APP_SECRET_KEY': secrets.token_urlsafe(48), 'FIELD_ENCRYPTION_KEY': secrets.token_urlsafe(48),
        'BOOTSTRAP_ADMIN_EMAIL': 'audit@example.com', 'BOOTSTRAP_ADMIN_PASSWORD': 'Audit-'+secrets.token_urlsafe(25),
        'BOOTSTRAP_WORKSPACE_SLUG': 'audit', 'COOKIE_SECURE': 'false',
        'SNAPSHOT_DIR': str(Path(temp)/'snapshots'), 'IMPORT_DIR': str(Path(temp)/'imports'),
        'ARTIFACT_DIR': str(Path(temp)/'artifacts'), 'REPORT_DIR': str(Path(temp)/'reports'),
    })
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]
    with open(Path(temp)/'server.log', 'w+', encoding='utf-8') as log:
        proc = subprocess.Popen([sys.executable, str(Path('scripts/subpath_mock_server.py').resolve()), str(port), temp], env=env, cwd=temp, stdout=log, stderr=subprocess.STDOUT)
        try:
            base = f'http://127.0.0.1:{port}'
            for _ in range(120):
                if proc.poll() is not None:
                    log.seek(0); raise RuntimeError('Server exited: '+log.read()[-4000:])
                try:
                    response = httpx.get(base+'/soft/api/v1/ping', timeout=1)
                    if response.status_code == 200: break
                except httpx.TransportError: pass
                time.sleep(.25)
            else: raise RuntimeError('Server did not become ready')
            with httpx.Client(base_url=base, timeout=20, follow_redirects=False) as client:
                def check(path, expected=200):
                    response=client.get(path)
                    assert response.status_code == expected, (path,response.status_code,response.text[:300])
                    return response
                assert check('/soft',307).headers['location']=='/soft/'
                assert check('/soft/',302).headers['location']=='/soft/login'
                assert check('/api/v1/ping',404)
                login_page=check('/soft/login').text
                assert 'content="/soft"' in login_page and 'src="/soft/static/login.js"' in login_page
                response=client.post('/soft/api/v1/auth/login',json={'email':env['BOOTSTRAP_ADMIN_EMAIL'],'password':env['BOOTSTRAP_ADMIN_PASSWORD']})
                assert response.status_code == 200, (response.status_code,response.text)
                assert all('Path=/soft' in cookie for cookie in response.headers.get_list('set-cookie'))
                csrf=response.json()['csrf_token']
                workspace_id=response.json()['workspace']['id']
                page=check('/soft/').text
                from html.parser import HTMLParser
                from urllib.parse import urljoin, urlsplit
                class Links(HTMLParser):
                    def __init__(self): super().__init__(); self.links=set()
                    def handle_starttag(self, tag, attrs):
                        for k,v in attrs:
                            if k in ('href','src') and v and not v.startswith(('#','data:','mailto:','javascript:')): self.links.add(v)
                paths=set()
                for page_path, body in [('/soft/',page),('/soft/login',login_page),('/soft/docs',check('/soft/docs').text),('/soft/static/api-guide.html',check('/soft/static/api-guide.html').text)]:
                    parser=Links(); parser.feed(body)
                    for link in parser.links:
                        target=urlsplit(urljoin(base+page_path,link))
                        if target.netloc == urlsplit(base).netloc and target.path.startswith('/soft/'):
                            paths.add(target.path + (('?'+target.query) if target.query else ''))
                failures=[]
                for path in sorted(paths):
                    response=client.get(path)
                    if response.status_code not in (200,304): failures.append((path,response.status_code))
                assert not failures, failures
                schema=check('/soft/openapi.json').json()
                assert {'url':'/soft'} in schema.get('servers',[])
                csrf=check('/soft/api/v1/auth/me').json()['csrf_token']
                check('/soft/api/v1/dashboard/stats')
                missing=client.get('/soft/api/v1/open/sources')
                assert missing.status_code==401 and isinstance(missing.json()['detail'],dict)
                response=client.post('/soft/api/v1/api-keys',headers={'X-CSRF-Token':csrf},json={'name':'audit', 'scope':'full'})
                assert response.status_code==200, (response.status_code,response.text)
                key=response.json()['key']
                response=client.get('/soft/api/v1/open/sources',headers={'X-API-Key':key})
                assert response.status_code==200, (response.status_code,response.text)
                assert 'X-RateLimit-Limit' in response.headers
                # Execute the downloadable clients using a real prefixed base.
                client_env={**env,'RADAR_BASE':base+'/soft','RADAR_API_KEY':key,'PYTHONUTF8':'1'}
                samples=[
                    [sys.executable,'app/static/api-examples/radar_business.py','GET','/api/v1/open/capabilities'],
                    [sys.executable,'app/static/api-examples/radar_sync.py','--mode','targeted-current','--output',str(Path(temp)/'items.json')],
                    ['node','app/static/api-examples/radar_query.mjs','targeted-current'],
                ]
                for command in samples:
                    result=subprocess.run(command,env=client_env,capture_output=True,text=True,encoding='utf-8',timeout=45)
                    assert result.returncode==0,(command[1],result.stderr[-1000:])
                print('Downloadable API clients:',len(samples),'passed')
                # Authenticated internal CRUD against the disposable database.
                headers={'X-CSRF-Token':csrf}
                created=client.post('/soft/api/v1/library/items',headers=headers,json={'name':'Prefix audit item','check_now':False})
                assert created.status_code==201,(created.status_code,created.text)
                item_id=created.json()['id']
                assert client.get('/soft/api/v1/library/items/'+item_id).status_code==200
                changed=client.patch('/soft/api/v1/library/items/'+item_id,headers=headers,json={'publisher':'Prefix audit'})
                assert changed.status_code==200,(changed.status_code,changed.text)
                removed=client.delete('/soft/api/v1/library/items/'+item_id,headers=headers)
                assert removed.status_code==200,(removed.status_code,removed.text)
                # The open business adapter must preserve the same CRUD
                # behavior and workspace security under the mounted prefix.
                business_headers={'X-API-Key':key}
                created=client.post('/soft/api/v1/open/business/library/items',headers=business_headers,json={'name':'Business prefix audit item','check_now':False})
                assert created.status_code==201,(created.status_code,created.text)
                business_item=created.json()['id']
                assert client.get('/soft/api/v1/open/business/library/items/'+business_item,headers=business_headers).status_code==200
                changed=client.patch('/soft/api/v1/open/business/library/items/'+business_item,headers=business_headers,json={'publisher':'Business prefix audit'})
                assert changed.status_code==200,(changed.status_code,changed.text)
                removed=client.delete('/soft/api/v1/open/business/library/items/'+business_item,headers=business_headers)
                assert removed.status_code==200,(removed.status_code,removed.text)
                read_key=client.post('/soft/api/v1/api-keys',headers=headers,json={'name':'read-only audit','scope':'catalog:read'})
                assert read_key.status_code==200,(read_key.status_code,read_key.text)
                limited={'X-API-Key':read_key.json()['key']}
                assert client.get('/soft/api/v1/open/business/library/items',headers=limited).status_code==403
                assert client.get('/soft/api/v1/library/items',headers=limited).status_code==403
                from subpath_business_audit import run as run_positive_business_cases
                def run_import(task_id):
                    subprocess.run([sys.executable,str(Path('scripts/subpath_run_import.py').resolve()),task_id,temp],env=env,cwd=temp,check=True,capture_output=True)
                positive_cases=run_positive_business_cases(client,key,run_import)
                print('Authenticated business success cases:',len(positive_cases))
                fixture_item=client.post('/soft/api/v1/library/items',headers={'X-API-Key':key},json={'name':'Fixture item','check_now':False})
                assert fixture_item.status_code==201,(fixture_item.status_code,fixture_item.text)
                seeded_json=subprocess.check_output([sys.executable,str(Path('scripts/subpath_seed.py').resolve()),workspace_id,fixture_item.json()['id'],temp],env=env,cwd=temp,text=True,encoding='utf-8')
                fixtures=json.loads(seeded_json)
                from subpath_resource_audit import run as run_resource_cases
                resource_cases=run_resource_cases(client,key,fixtures,fixture_item.json()['id'])
                print('Authenticated seeded resource cases:',len(resource_cases))
                # Real browser: submit the login form, visit every sidebar page,
                # and record requests escaping the application prefix.
                from playwright.sync_api import sync_playwright
                with sync_playwright() as playwright:
                    browser=playwright.chromium.launch(headless=True)
                    context=browser.new_context()
                    tab=context.new_page()
                    escaped=[]; js_errors=[]
                    tab.on('request',lambda req: escaped.append(req.url) if req.url.startswith(base) and not urlsplit(req.url).path.startswith('/soft/') else None)
                    tab.on('pageerror',lambda err: js_errors.append(str(err)))
                    tab.goto(base+'/soft/login',wait_until='networkidle')
                    tab.fill('input[name=email]',env['BOOTSTRAP_ADMIN_EMAIL'])
                    tab.fill('input[name=password]',env['BOOTSTRAP_ADMIN_PASSWORD'])
                    tab.click('#login-form button[type=submit]')
                    tab.wait_for_url('**/soft/',timeout=15000)
                    tab.wait_for_load_state('networkidle')
                    pages=tab.locator('.nav-item[data-page]').evaluate_all('(nodes) => nodes.map(n => n.dataset.page)')
                    for page_name in pages:
                        item=tab.locator('.nav-item[data-page="'+page_name+'"]')
                        group=item.evaluate('(node) => node.closest(".nav-sub")?.id')
                        if group:
                            toggle=tab.locator('.nav-group-toggle[aria-controls="'+group+'"]')
                            if toggle.get_attribute('aria-expanded') != 'true': toggle.click()
                        item.click()
                        tab.wait_for_timeout(200)
                    tab.wait_for_load_state('networkidle',timeout=20000)
                    assert not escaped, escaped
                    assert not js_errors, js_errors
                    print('Browser: login and',len(pages),'navigation pages passed')
                    browser.close()
                # Exercise every published internal and open operation with an
                # anonymous client and deliberately invalid bodies. This checks
                # routing and authentication without executing write actions.
                schema_code = ("import json; from fastapi.openapi.utils import get_openapi; "
                               "from app.main import app; "
                               "print(json.dumps(get_openapi(title='audit',version='1',routes=app.routes)['paths']))")
                inventory=json.loads(subprocess.check_output([sys.executable, '-c', schema_code], env=env, text=True, encoding='utf-8'))
                outcomes=[]
                with httpx.Client(base_url=base, timeout=20, follow_redirects=False) as anonymous:
                    for route, operations in sorted(inventory.items()):
                        url='/soft'+re.sub(r'\{[^}]+\}', '00000000-0000-0000-0000-000000000000', route)
                        for method in operations:
                            if method not in ('get','post','put','patch','delete'): continue
                            try:
                                result=anonymous.request(method, url, content=b'{}', headers={'Content-Type':'application/json'})
                                outcomes.append({'method':method.upper(),'route':route,'status':result.status_code})
                            except httpx.HTTPError as exc:
                                outcomes.append({'method':method.upper(),'route':route,'error':type(exc).__name__})
                seeded=client.post('/soft/api/v1/library/items',headers={'X-CSRF-Token':csrf},json={'name':'GET audit item','check_now':False})
                assert seeded.status_code==201,(seeded.status_code,seeded.text)
                sample_item=seeded.json()['id']
                # Also exercise every GET with an authenticated owner and a
                # full API key. Placeholder IDs may legitimately return 404;
                # validation failures are retained for manual review.
                authenticated=[]
                for route, operations in sorted(inventory.items()):
                    if 'get' not in operations: continue
                    route_sample=route.replace('{source}', 'tencent').replace('{item_id}', sample_item)
                    url='/soft'+re.sub(r'\{[^}]+\}', '00000000-0000-0000-0000-000000000000', route_sample)
                    try:
                        result=client.get(url,headers={'X-API-Key':key})
                        authenticated.append({'route':route,'status':result.status_code})
                    except httpx.HTTPError as exc:
                        authenticated.append({'route':route,'error':type(exc).__name__})
                print('Authenticated GET probes:',len(authenticated),'statuses:',dict(Counter(str(x.get('status',x.get('error'))) for x in authenticated)))
                read_bad=[r for r in authenticated if r.get('status',0)>=500 or 'error' in r or r.get('status')==405]
                if read_bad: print('Authenticated GET probes needing review:',json.dumps(read_bad,ensure_ascii=False))
                # Exercise authenticated write routing with malformed JSON or
                # nonexistent resource IDs. Endpoints with no required body
                # and no ID are skipped: they may send notifications or start
                # actual collection jobs. All calls use the disposable database.
                write_results=[]; skipped=[]
                excluded={('/api/v1/auth/login','post'),('/api/v1/auth/logout','post')}
                for route, operations in sorted(inventory.items()):
                    for method, operation in operations.items():
                        if method not in ('post','put','patch','delete'): continue
                        if (route,method) in excluded or ('{' not in route and not operation.get('requestBody')):
                            skipped.append({'method':method.upper(),'route':route}); continue
                        url='/soft'+re.sub(r'\{[^}]+\}', '00000000-0000-0000-0000-000000000000', route)
                        try:
                            result=client.request(method,url,content=b'{',headers={'X-API-Key':key,'Content-Type':'application/json'})
                            write_results.append({'method':method.upper(),'route':route,'status':result.status_code})
                        except httpx.HTTPError as exc:
                            write_results.append({'method':method.upper(),'route':route,'error':type(exc).__name__})
                write_bad=[r for r in write_results if r.get('status',0)>=500 or 'error' in r or r.get('status')==405]
                print('Authenticated write probes:',len(write_results),'statuses:',dict(Counter(str(x.get('status',x.get('error'))) for x in write_results)),'skipped:',len(skipped))
                if write_bad: print('Authenticated write probes needing review:',json.dumps(write_bad,ensure_ascii=False))
                # No external configuration is loaded by the server: empty
                # notification channels and an empty SMTP record guarantee
                # these tests cannot send a message. No workers are running.
                action_results=[]
                for entry in skipped:
                    route=entry['route']
                    if route in ('/api/v1/auth/login','/api/v1/auth/logout'): continue
                    result=client.post('/soft'+route,headers={'X-API-Key':key})
                    action_results.append({'route':route,'status':result.status_code})
                    if route.endswith('/notifications/test-environment'):
                        assert result.status_code==200 and result.json()['status']=='no_channels_configured'
                    elif route.endswith('/email-report/test'):
                        assert result.status_code==200 and result.json()['status']=='sent'
                    elif route.endswith('/heat/run'):
                        assert result.status_code==400
                    elif route.endswith('/library/check-all'):
                        assert result.status_code==200
                print('Authenticated no-body actions:',len(action_results),'tested with notification channels disabled, no workers; email delivery mocked')
                output=Path('validation/soft_route_audit.json')
                output.parent.mkdir(exist_ok=True)
                report={'note':'Negative probes are separate from successful workflow evidence; outbound adapters are mocked.', 'results':outcomes, 'authenticated_get':authenticated, 'authenticated_write':write_results, 'write_skipped':skipped, 'no_body_actions':action_results, 'positive_business':positive_cases, 'seeded_resources':resource_cases,'outbound_effects':'SMTP, webhook transport, source probe, collector and heat query mocked in isolated audit server'}
                bad=[r for r in outcomes if r.get('status',0)>=500 or 'error' in r or r.get('status')==405]
                print('API route probes:',len(outcomes),'statuses:',dict(Counter(str(x.get('status',x.get('error'))) for x in outcomes)))
                if bad: print('Route probes needing review:',json.dumps(bad,ensure_ascii=False))
                assert not bad and not read_bad and not write_bad, (bad,read_bad,write_bad)
                csrf=check('/soft/api/v1/auth/me').json()['csrf_token']
                response=client.post('/soft/api/v1/auth/logout',headers={'X-CSRF-Token':csrf})
                assert response.status_code==200 and all('Path=/soft' in c for c in response.headers.get_list('set-cookie'))
                successful=[dict(x,method='GET') for x in authenticated if 200<=x.get('status',0)<300]
                successful += positive_cases+resource_cases
                successful += [dict(x,method='POST') for x in action_results if 200<=x.get('status',0)<300]
                successful += [{'method':'GET','route':'/','status':200},{'method':'GET','route':'/login','status':200},
                               {'method':'POST','route':'/api/v1/auth/login','status':200},
                               {'method':'POST','route':'/api/v1/auth/logout','status':response.status_code}]
                covered={(x['method'],x['route']) for x in successful}
                required={(method.upper(),route) for route,operations in inventory.items() for method in operations if method in ('get','post','put','patch','delete')}
                missing=sorted(required-covered)
                assert not missing, ('No successful workflow evidence for',missing)
                from datetime import datetime,timezone
                report.update(verified_at=datetime.now(timezone.utc).isoformat(),
                              coverage={'required':len(required),'covered':len(required & covered),'missing':missing},
                              successful_operations=[{'method':method,'route':route} for method,route in sorted(required & covered)],
                              local_links=sorted(paths),browser_navigation_pages=pages)
                output.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
                print('Successful operation coverage:',len(required & covered),'/',len(required))
                print('PASS: prefix routing, login/logout cookies, open API security, Swagger schema,',len(paths),'local page links')
        finally:
            proc.terminate()
            try: proc.wait(timeout=15)
            except subprocess.TimeoutExpired: proc.kill(); proc.wait()
