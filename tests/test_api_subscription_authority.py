from datetime import timedelta
from uuid import uuid4
import json,secrets
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker
from app.config import Settings
from app.models import ApiKey,ChannelType,DiscoveryEvent,EventType,NotificationChannel,NotificationOutbox,NotificationStatus,StoreListing,WatchRule,Workspace
from app.security import encrypt_secret
from app.services.api_access import subscription_delivery_allowed
from app.services import notifications
from app.timeutil import utcnow

async def seed(session):
    workspace=Workspace(name='Audit',slug=uuid4().hex);session.add(workspace);await session.flush()
    key=ApiKey(workspace_id=workspace.id,name='key',prefix='psr_test',key_hash=uuid4().hex,scopes=['catalog:webhook'])
    session.add(key);await session.flush()
    return workspace,key

@pytest.mark.parametrize('state',['expired','revoked','scope','workspace','feature','foreign','valid'])
async def test_delivery_authority_state(db_session,state):
    workspace,key=await seed(db_session)
    settings=Settings(_env_file=None)
    target=workspace.id
    if state=='expired':key.expires_at=utcnow()-timedelta(seconds=1)
    if state=='revoked':key.is_active=False
    if state=='scope':key.scopes=['catalog:read']
    if state=='workspace':workspace.is_active=False
    if state=='feature':settings.open_api_subscriptions_enabled=False
    if state=='foreign':target=str(uuid4())
    assert await subscription_delivery_allowed(db_session,key.id,target,settings)==(state=='valid')

async def test_default_internal_rule_does_not_bypass_external_filters(db_session,monkeypatch):
    workspace,key=await seed(db_session)
    channel=NotificationChannel(workspace_id=workspace.id,name='subscription',channel_type=ChannelType.WEBHOOK,created_by_api_key_id=key.id,config_encrypted='unused',is_enabled=True)
    listing=StoreListing(source='tencent',store_item_id='audit',name='Public Software',normalized_name='public software',content_fingerprint='a'*64)
    db_session.add_all([channel,listing]);await db_session.flush()
    event=DiscoveryEvent(listing_id=listing.id,event_type=EventType.STORE_FIRST_SEEN,changed_fields=[])
    db_session.add(event);await db_session.flush()
    db_session.add_all([WatchRule(workspace_id=workspace.id,name='all internal',channel_ids=[]),WatchRule(workspace_id=workspace.id,name='external filter',keywords=['never matches this software'],channel_ids=[channel.id],created_by_api_key_id=key.id)])
    await db_session.flush()
    settings=Settings(_env_file=None,notifications_enabled=True)
    assert await notifications.enqueue_event_notifications(db_session,event,listing,settings)==0
    # A pre-fix producer may already have queued the same filtered-out event.
    out=NotificationOutbox(workspace_id=workspace.id,channel_id=channel.id,event_id=event.id,
                           channel_key='db:'+channel.id,channel='webhook',next_attempt_at=utcnow()-timedelta(seconds=1))
    db_session.add(out);await db_session.commit()
    monkeypatch.setattr('app.db.SessionLocal',async_sessionmaker(db_session.bind,expire_on_commit=False))
    async def forbidden(*args,**kwargs):raise AssertionError('filtered webhook attempted')
    monkeypatch.setattr(notifications,'send_channel_config',forbidden)
    result=await notifications.process_pending_once(settings)
    assert result['dead']==1 and result['sent']==0 and result['failed']==0

@pytest.mark.parametrize('state',['expired','feature'])
async def test_pending_delivery_checks_current_api_authority(db_session,monkeypatch,state):
    workspace,key=await seed(db_session)
    settings=Settings(_env_file=None,notifications_enabled=True,notification_batch_size=1,app_secret_key=secrets.token_urlsafe(48))
    if state=='expired':key.expires_at=utcnow()-timedelta(seconds=1)
    if state=='feature':settings.open_api_subscriptions_enabled=False
    channel=NotificationChannel(workspace_id=workspace.id,name='pending',channel_type=ChannelType.WEBHOOK,created_by_api_key_id=key.id,config_encrypted=encrypt_secret(json.dumps({'url':'https://example.com/'}),settings),is_enabled=True)
    db_session.add(channel);await db_session.flush()
    out=NotificationOutbox(workspace_id=workspace.id,channel_id=channel.id,channel_key='db:'+channel.id,channel='webhook',next_attempt_at=utcnow()-timedelta(seconds=1))
    db_session.add(out);await db_session.commit();out_id=out.id
    monkeypatch.setattr('app.db.SessionLocal',async_sessionmaker(db_session.bind,expire_on_commit=False))
    async def forbidden(*args,**kwargs):raise AssertionError('unauthorized webhook attempted')
    monkeypatch.setattr(notifications,'send_channel_config',forbidden)
    result=await notifications.process_pending_once(settings)
    assert result['dead']==1 and result['sent']==0 and result['failed']==0
    db_session.expire_all()
    row=await db_session.get(NotificationOutbox,out_id)
    assert row.status==NotificationStatus.DEAD
