"""20 fresh audit rounds over real HTTP and an isolated PostgreSQL schema.
Run only with tmp/api-audit20/server.json created by the dedicated audit server.
No production token/key is written to evidence.
"""
from __future__ import annotations
import asyncio,json,re,secrets,sys,time,uuid
from datetime import timedelta
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import httpx
from sqlalchemy import delete,func,select,text
from sqlalchemy.ext.asyncio import create_async_engine,async_sessionmaker
from app.config import get_settings
from app.models import DiscoveryEvent,StoreListing,EventType,ApiKey,ApiKeyRateWindow,ApiRequestLog,AuditLog,NotificationChannel,NotificationOutbox,NotificationStatus,ChannelType,User,UserRole,WatchRule,Workspace
from app.security import hash_password,encrypt_secret
from app.timeutil import utcnow

class Audit:
 def __init__(self,label):
  self.label=label;self.meta=json.loads(Path('tmp/api-audit20/server.json').read_text())
  assert re.fullmatch('audit_api_[0-9a-f]{32}',self.meta['schema'])
  self.engine=create_async_engine(get_settings().database_url,connect_args={'server_settings':{'search_path':self.meta['schema']}},pool_size=8,max_overflow=16)
  self.maker=async_sessionmaker(self.engine,expire_on_commit=False)
  self.base=f"http://127.0.0.1:{self.meta['port']}";self.client=httpx.AsyncClient(base_url=self.base,timeout=30,trust_env=False)
  self.other=httpx.AsyncClient(base_url=self.base,timeout=30,trust_env=False)
  self.events=[];self.rounds=[];self.prefix=uuid.uuid4().hex[:8]
 async def req(self,method,path,*,client=None,**kwargs):
  start=time.monotonic();r=await (client or self.client).request(method,'/api/v1'+path,**kwargs)
  self.events.append({'method':method,'path':path,'status':r.status_code,'duration_ms':round((time.monotonic()-start)*1000,2)})
  return r
 async def key(self,scope='catalog:read',limit=10000):
  r=await self.req('POST','/api-keys',json={'name':f'audit-{self.prefix}-{uuid.uuid4().hex[:8]}','scope':scope,'expires_in_days':30,'rate_limit_per_hour':limit})
  assert r.status_code==200,'create failed '+str(r.status_code)
  return r.json()['id'],r.json()['key']
 async def setup(self):
  async with self.engine.connect() as c:assert (await c.execute(text('select current_schema()'))).scalar_one()==self.meta['schema']
  async with self.maker() as s:
   row=await s.scalar(select(User).where(User.email.in_([self.meta['email'],self.meta['email'].replace('@example.test','@example.com')])));row.email=row.email.replace('@example.test','@example.com');self.meta['email']=row.email;await s.commit()
  r=await self.req('POST','/auth/login',json={'email':self.meta['email'],'password':self.meta['password']});assert r.status_code==200
  self.csrf=r.json()['csrf_token'];self.client.headers['X-CSRF-Token']=self.csrf
  async with self.maker() as s:
   self.ws=(await s.scalar(select(Workspace).where(Workspace.slug=='audit-primary'))).id
   other=Workspace(name='Audit foreign',slug='foreign-'+self.prefix);s.add(other);await s.flush();self.foreign=other.id
   password=secrets.token_urlsafe(24)+'Aa1!';email=self.prefix+'@example.com'
   s.add(User(workspace_id=other.id,email=email,display_name='foreign',role=UserRole.OWNER,password_hash=hash_password(password),is_active=True));await s.commit()
  r=await self.req('POST','/auth/login',client=self.other,json={'email':email,'password':password});assert r.status_code==200
  self.other.headers['X-CSRF-Token']=r.json()['csrf_token']
 async def logs(self,key_id,days=40,count=1,status=200,path='/api/v1/open/audit-fixture'):
  async with self.maker() as s:
   rows=[ApiRequestLog(api_key_id=key_id,method='GET',path=path,status_code=status,duration_ms=1200,request_id=uuid.uuid4().hex,created_at=utcnow()-timedelta(days=days)) for _ in range(count)]
   s.add_all(rows);await s.commit();return [r.id for r in rows]
 async def one(self,n,name,fn):
  start=time.monotonic();event_start=len(self.events)
  try:
   details=await fn();status='passed';error=None
  except Exception as exc:status='failed';error=type(exc).__name__+': '+str(exc)[:350];details=None
  self.rounds.append({'round':n,'focus':name,'status':status,'error':error,'details':details,'requests':len(self.events)-event_start,'seconds':round(time.monotonic()-start,3)})
  print(json.dumps(self.rounds[-1],ensure_ascii=False),flush=True)
 async def execute(self):
  await self.setup()
  async def r1():
   async with httpx.AsyncClient(base_url=self.base,trust_env=False) as c:
    for path,expected in [('/ping',200),('/api-governance/overview',401),('/open/meta',401)]:assert (await self.req('GET',path,client=c)).status_code==expected
  async def r2():
   for headers in [{},{'Authorization':'Basic ignored'}]:
    async with httpx.AsyncClient(base_url=self.base,cookies=self.client.cookies,headers=headers,trust_env=False) as c:
     assert (await self.req('PUT','/api-governance/log-policy',client=c,json={'retention_days':30})).status_code==403
  async def r3():
   _,raw=await self.key()
   async with httpx.AsyncClient(base_url=self.base,headers={'X-API-Key':raw},trust_env=False) as c:
    for path in ['/api-keys','/api-governance/overview','/api-request-logs']:assert (await self.req('GET',path,client=c)).status_code==403
  async def r4():
   key,_=await self.key()
   for method,path,kwargs in [('PATCH',f'/api-keys/{key}',{'json':{'name':'attack'}}),('POST',f'/api-keys/{key}/rotate',{}),('DELETE',f'/api-keys/{key}',{})]:assert (await self.req(method,path,client=self.other,**kwargs)).status_code==404
   async with self.maker() as session:
    channel=NotificationChannel(workspace_id=self.foreign,name='foreign-'+self.prefix,channel_type=ChannelType.WEBHOOK,config_encrypted='unused');session.add(channel);await session.commit();cid=channel.id
   assert (await self.req('POST','/watch-rules',json={'name':'bad-channel-'+self.prefix,'channel_ids':[cid]})).status_code==422
  async def r5():
   async with httpx.AsyncClient(base_url=self.base,trust_env=False) as c:await self.req('GET','/open/meta',client=c)
   r=await self.req('GET','/api-request-logs',client=self.other,params={'api_key_id':'anonymous'})
   assert r.status_code==403 or r.json()['total']==0,'foreign workspace reads shared anonymous IP/path/request IDs'
  async def r6():
   key,_=await self.key()
   for data in [{'name':' '},{'scope':None},{'rate_limit_per_hour':0},{'expires_in_days':0},{'is_active':True}]:assert (await self.req('PATCH',f'/api-keys/{key}',json=data)).status_code==422
   _,raw=await self.key('catalog:webhook')
   assert (await self.req('POST','/open/subscriptions',headers={'X-API-Key':raw},json={'name':'   ','url':'https://example.com/audit'})).status_code==422,'whitespace-only subscription name accepted'
  async def r7():
   r=await self.req('POST','/api-keys',json={'name':'audit-secret-'+self.prefix,'scope':'catalog:read','expires_in_days':30})
   assert r.status_code==200 and r.headers.get('cache-control')=='no-store'
   raw=r.json()['key'];keys=await self.req('GET','/api-keys');assert raw not in keys.text and 'key_hash' not in keys.text
  async def r8():
   key,raw=await self.key(limit=1)
   assert (await self.req('GET','/open/meta',headers={'X-API-Key':raw})).status_code==200
   assert (await self.req('PATCH',f'/api-keys/{key}',json={'rate_limit_per_hour':2,'description':'owner','name':'renewed'})).status_code==200
   assert (await self.req('GET','/open/meta',headers={'X-API-Key':raw})).status_code==200
   assert (await self.req('GET','/open/meta',headers={'X-API-Key':raw})).status_code==429
  async def r9():
   _,raw=await self.key(limit=5)
   responses=await asyncio.gather(*[self.req('GET','/open/meta',headers={'X-API-Key':raw}) for _ in range(16)])
   codes=[r.status_code for r in responses];assert codes.count(200)==5 and codes.count(429)==11,str(codes)
   return {'parallel':16,'allowed':5,'rejected':11}
  async def r10():
   key,raw=await self.key(limit=1);await self.req('GET','/open/meta',headers={'X-API-Key':raw})
   await self.logs(key)
   r=await self.req('POST','/api-governance/log-cleanup',json={'older_than_days':30,'dry_run':False});assert r.status_code==200
   assert (await self.req('GET','/open/meta',headers={'X-API-Key':raw})).status_code==429
   async with self.maker() as s:assert await s.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action=='api_logs.cleaned'))
  async def r11():
   key,raw=await self.key()
   async with self.maker() as s:
    row=await s.get(ApiKey,key);row.expires_at=utcnow()-timedelta(seconds=1);await s.commit()
   assert (await self.req('GET','/open/meta',headers={'X-API-Key':raw})).status_code==401
   assert (await self.req('POST',f'/api-keys/{key}/enable')).status_code==409
   await self.req('PATCH',f'/api-keys/{key}',json={'expires_in_days':30})
   assert (await self.req('GET','/open/meta',headers={'X-API-Key':raw})).status_code==200
  async def r12():
   key,raw=await self.key(limit=2);await self.req('GET','/open/meta',headers={'X-API-Key':raw})
   r=await self.req('POST',f'/api-keys/{key}/rotate');assert r.status_code==200
   new=r.json()['key'];assert r.json()['id']==key and r.headers.get('cache-control')=='no-store'
   assert (await self.req('GET','/open/meta',headers={'X-API-Key':raw})).status_code==401
   assert (await self.req('GET','/open/meta',headers={'X-API-Key':new})).status_code==200
   assert (await self.req('GET','/open/meta',headers={'X-API-Key':new})).status_code==429
   async with self.maker() as session:
    channel=NotificationChannel(workspace_id=self.ws,name='orphan-'+self.prefix,channel_type=ChannelType.WEBHOOK,config_encrypted='unused',created_by_api_key_id=key,is_enabled=True);session.add(channel);await session.commit();cid=channel.id
   assert (await self.req('DELETE',f'/api-keys/{key}')).status_code==200
   async with self.maker() as session:assert not (await session.get(NotificationChannel,cid)).is_enabled
  async def r13():
   key,raw=await self.key();r=await self.req('GET','/open/meta?secret=do-not-log',headers={'X-API-Key':raw,'X-Request-ID':'untrusted-input'})
   rid=r.headers['X-Request-ID'];assert rid!='untrusted-input'
   page=(await self.req('GET','/api-request-logs',params={'request_id':rid})).json();assert page['total']==1 and 'do-not-log' not in page['items'][0]['path']
   assert (await self.req('GET','/api-request-logs',params={'path':'%'})).json()['total']==0
   assert (await self.req('GET','/api-request-logs',params={'since':'2026-10-27','until':'2026-10-26'})).status_code==422
  async def r14():
   key,_=await self.key()
   async with self.maker() as s:
    row=await s.get(ApiKey,key);row.name='\t=HYPERLINK(audit)';await s.commit()
   await self.logs(key,days=0)
   r=await self.req('GET','/api-governance/log-export',params={'api_key_id':key});assert r.status_code==200 and "'\t=HYPERLINK" in r.text
   assert (await self.req('GET','/api-governance/log-export?limit=501')).status_code==422
  async def r15():
   key,_=await self.key();ids=await self.logs(key,days=45)
   assert (await self.req('PUT','/api-governance/log-policy',json={'retention_days':90})).status_code==200
   r=(await self.req('POST','/api-governance/log-cleanup',json={'older_than_days':90})).json();assert r['deleted']==0
   async with self.maker() as s:assert await s.get(ApiRequestLog,ids[0]) is not None
   await self.req('PUT','/api-governance/log-policy',json={'retention_days':None})
   assert (await self.req('POST','/api-governance/log-cleanup',json={'older_than_days':30,'cutoff':utcnow().isoformat(),'dry_run':False})).status_code==422
  async def r16():
   key,_=await self.key();await self.logs(key,count=5003)
   preview=(await self.req('POST','/api-governance/log-cleanup',json={'older_than_days':30})).json();assert preview['matched']>=5003
   result=(await self.req('POST','/api-governance/log-cleanup',json={'older_than_days':30,'cutoff':preview['cutoff'],'dry_run':False})).json()
   assert result['deleted']==5000 and result['remaining']>=3,str(result)
   return {'matched':preview['matched'],'deleted':result['deleted'],'remaining':result['remaining']}
  async def r17():
   key,_=await self.key();await self.logs(key,count=23)
   results=await asyncio.gather(*[self.req('POST','/api-governance/log-cleanup',json={'older_than_days':30,'dry_run':False}) for _ in range(3)])
   assert all(r.status_code==200 for r in results)
   assert (await self.req('POST','/api-governance/log-cleanup',json={'older_than_days':30})).json()['matched']==0
  async def r18():
   key,raw=await self.key('catalog:webhook');headers={'X-API-Key':raw}
   bad=await self.req('POST','/open/subscriptions',headers=headers,json={'name':'ssrf','url':'http://127.0.0.1:1/'})
   assert bad.status_code==400
   responses=await asyncio.gather(*[self.req('POST','/open/subscriptions',headers=headers,json={'name':f'parallel-{self.prefix}-{i}','url':'https://example.com/audit'}) for i in range(8)])
   successes=sum(r.status_code==200 for r in responses)
   assert successes==2, f'cap=2 but concurrent successes={successes}, statuses={[r.status_code for r in responses]}'
   assert all(r.headers.get('cache-control')=='no-store' for r in responses if r.status_code==200),'subscription signing secret response is cacheable'
   return {'parallel':8,'subscription_successes':successes}
  async def r19():
   from app import db
   from app.services import notifications
   key,_=await self.key('catalog:webhook');settings=get_settings().model_copy(update={'notifications_enabled':True,'notification_batch_size':1})
   async with self.maker() as s:
    row=await s.get(ApiKey,key);row.expires_at=utcnow()-timedelta(seconds=1)
    channel=NotificationChannel(workspace_id=self.ws,name='expired-'+self.prefix,channel_type=ChannelType.WEBHOOK,created_by_api_key_id=key,is_enabled=True,config_encrypted=encrypt_secret(json.dumps({'url':'https://example.com/audit'}),settings));s.add(channel);await s.flush()
    out=NotificationOutbox(workspace_id=self.ws,channel_id=channel.id,channel='webhook',channel_key='db:'+channel.id,payload_json={'audit_only':True});s.add(out);await s.commit();out_id=out.id
   calls=[]
   async def sink(*args,**kwargs):calls.append(True);return type('Delivery',(),{'status_code':200})()
   saved_maker=db.SessionLocal;saved_send=notifications.send_channel_config
   try:
    db.SessionLocal=self.maker;notifications.send_channel_config=sink
    await notifications.process_pending_once(settings)
   finally:db.SessionLocal=saved_maker;notifications.send_channel_config=saved_send
   assert not calls,'expired API key still authorizes outbound webhook'
  async def r20():
   _,raw=await self.key();r=await self.req('GET','/open/audit-probe-error',headers={'X-API-Key':raw})
   assert r.status_code==500 and 'audit-private-sentinel' not in r.text
   rid=r.headers.get('X-Request-ID');assert rid
   page=(await self.req('GET','/api-request-logs',params={'request_id':rid})).json();assert page['total']==1 and page['items'][0]['status_code']==500
   key,raw=await self.key()
   async with self.maker() as s:
    row=await s.get(ApiKey,key);row.name='audit-commit-failure';await s.commit()
   async with self.engine.begin() as c:
    await c.execute(text("CREATE OR REPLACE FUNCTION audit_commit_failure() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN IF NEW.name = 'audit-commit-failure' THEN RAISE EXCEPTION 'audit injected commit failure'; END IF; RETURN NEW; END $$"))
    await c.execute(text('CREATE CONSTRAINT TRIGGER audit_commit_failure AFTER UPDATE ON api_keys DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION audit_commit_failure()'))
   try:
    r=await self.req('GET','/open/meta',headers={'X-API-Key':raw})
    assert r.status_code==503, 'quota commit failure returns '+str(r.status_code)+' instead of controlled 503'
   finally:
    async with self.engine.begin() as c:
     await c.execute(text('DROP TRIGGER audit_commit_failure ON api_keys'))
     await c.execute(text('DROP FUNCTION audit_commit_failure()'))
  names=['鉴权与匿名入口','Cookie CSRF 与混合认证','只读 Key 内部越权','跨工作区密钥 IDOR','匿名日志租户隔离','输入边界与字段白名单','密钥一次展示与缓存','配置编辑与配额继承','真实并发限流','清理不重置配额与审计','到期与续期状态机','轮换旧密钥与配额保留','筛选注入与请求关联','CSV 公式注入与导出上限','保留期与预览边界','真实 5003 条日志分批删除','真实并发清理','订阅 SSRF 与并发配额','到期密钥出站投递守卫','真实 500 错误与落库追踪']
  for n,(name,fn) in enumerate(zip(names,[r1,r2,r3,r4,r5,r6,r7,r8,r9,r10,r11,r12,r13,r14,r15,r16,r17,r18,r19,r20]),1):await self.one(n,name,fn)
  folder=Path('docs/api-audit20-20261026');folder.mkdir(exist_ok=True)
  report={'label':self.label,'transport':'real uvicorn TCP HTTP','database':'isolated PostgreSQL schema','rounds':self.rounds,'requests':self.events,'total_requests':len(self.events)}
  (folder/(self.label+'.json')).write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
  await self.client.aclose();await self.other.aclose();await self.engine.dispose()
  return sum(r['status']=='failed' for r in self.rounds)
if __name__=='__main__':
 sys.stdout.reconfigure(encoding='utf-8')
 raise SystemExit(asyncio.run(Audit(sys.argv[1] if len(sys.argv)>1 else 'baseline').execute()))
