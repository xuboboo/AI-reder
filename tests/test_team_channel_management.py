from uuid import uuid4

from sqlalchemy import select

from test_auth_http_audit import (
    auth_client, auth_harness, audit_password_hashes, authenticated_login, seed_key,
    PREFIX, VIEWER_EMAIL, VIEWER_PASSWORD,
)
from app.models import ApiKey, AuditLog, NotificationChannel, User, WatchRule


async def test_team_edit_invalidates_old_sessions_and_revokes_keys_when_disabled(auth_client, auth_harness):
    async with auth_harness.client() as member_client:
        _, member_token = await authenticated_login(member_client, VIEWER_EMAIL, VIEWER_PASSWORD)
        key_id, raw_key = await seed_key(auth_harness, creator_id=auth_harness.viewer_id)
        async with auth_harness.maker() as session:
            channel = NotificationChannel(workspace_id=auth_harness.workspace_id, name='external',
                channel_type='webhook', is_enabled=True, config_encrypted='encrypted', created_by_api_key_id=key_id)
            rule = WatchRule(workspace_id=auth_harness.workspace_id, name='external', is_enabled=True,
                created_by_api_key_id=key_id)
            session.add_all([channel, rule])
            await session.commit()
            channel_id, rule_id = channel.id, rule.id
        csrf, _ = await authenticated_login(auth_client)
        response = await auth_client.patch(f'{PREFIX}/team/{auth_harness.viewer_id}',
            headers={'X-CSRF-Token': csrf}, json={'display_name':'  New Name ', 'role':'admin', 'is_active':False})
        assert response.status_code == 200, response.text
        assert response.json()['display_name'] == 'New Name'
        assert not response.json()['is_active']
        async with auth_harness.maker() as session:
            assert not (await session.get(ApiKey, key_id)).is_active
            assert not (await session.get(NotificationChannel, channel_id)).is_enabled
            assert not (await session.get(WatchRule, rule_id)).is_enabled
            assert await session.scalar(select(AuditLog).where(AuditLog.action == 'team.user_updated'))
        response = await auth_client.patch(f'{PREFIX}/team/{auth_harness.viewer_id}',
            headers={'X-CSRF-Token': csrf}, json={'is_active': True})
        assert response.status_code == 200
        member_client.cookies.clear()
        assert (await member_client.get(f'{PREFIX}/auth/me', headers={'Authorization':f'Bearer {member_token}'})).status_code == 401
        assert (await member_client.get(f'{PREFIX}/team', headers={'X-API-Key':raw_key})).status_code == 401


async def test_team_edit_rejects_self_demotion_and_null_values(auth_client, auth_harness):
    csrf, _ = await authenticated_login(auth_client)
    headers={'X-CSRF-Token':csrf}
    for payload in ({'role':'admin'}, {'is_active':False}):
        assert (await auth_client.patch(f'{PREFIX}/team/{auth_harness.owner_id}',headers=headers,json=payload)).status_code == 400
    for payload in ({'display_name':'  '}, {'role':None}, {'is_active':None}, {'password':None}):
        assert (await auth_client.patch(f'{PREFIX}/team/{auth_harness.viewer_id}',headers=headers,json=payload)).status_code == 422
    assert (await auth_client.patch(f'{PREFIX}/team/{auth_harness.other_id}',headers=headers,json={'role':'admin'})).status_code == 404


async def test_channel_edit_keeps_existing_config_and_supports_replacement(auth_client, auth_harness):
    csrf, _ = await authenticated_login(auth_client)
    headers={'X-CSRF-Token':csrf}
    original={'url':'https://example.com/first','bearer_token':'private'}
    response=await auth_client.post(f'{PREFIX}/channels',headers=headers,json={'name':'webhook','channel_type':'webhook','config':original})
    assert response.status_code == 200, response.text
    channel_id=response.json()['id']
    response=await auth_client.patch(f'{PREFIX}/channels/{channel_id}',headers=headers,json={'name':'renamed','is_enabled':False})
    assert response.status_code == 200, response.text
    assert response.json()['name'] == 'renamed' and not response.json()['is_enabled']
    from app.security import decrypt_secret
    import json
    async with auth_harness.maker() as session:
        row=await session.get(NotificationChannel,channel_id)
        assert json.loads(decrypt_secret(row.config_encrypted,auth_harness.settings)) == original
    changed={'url':'https://example.com/second','signing_secret':'new-secret'}
    response=await auth_client.patch(f'{PREFIX}/channels/{channel_id}',headers=headers,json={'config':changed,'is_enabled':True})
    assert response.status_code == 200, response.text
    async with auth_harness.maker() as session:
        row=await session.get(NotificationChannel,channel_id)
        assert row.is_enabled and json.loads(decrypt_secret(row.config_encrypted,auth_harness.settings)) == changed
    assert (await auth_client.patch(f'{PREFIX}/channels/{uuid4()}',headers=headers,json={'name':'x'})).status_code == 404

async def test_role_change_invalidates_session_without_disabling_account(auth_client, auth_harness):
    async with auth_harness.client() as member_client:
        _, old_token = await authenticated_login(member_client, VIEWER_EMAIL, VIEWER_PASSWORD)
        csrf, _ = await authenticated_login(auth_client)
        response = await auth_client.patch(f'{PREFIX}/team/{auth_harness.viewer_id}',
            headers={'X-CSRF-Token':csrf}, json={'role':'admin'})
        assert response.status_code == 200 and response.json()['is_active']
        member_client.cookies.clear()
        assert (await member_client.get(f'{PREFIX}/auth/me', headers={'Authorization':f'Bearer {old_token}'})).status_code == 401
        csrf2, _ = await authenticated_login(member_client, VIEWER_EMAIL, VIEWER_PASSWORD)
        assert csrf2

async def test_promotion_permanently_invalidates_full_keys_but_preserves_scoped_keys(auth_client, auth_harness):
    full_id, full_secret = await seed_key(auth_harness, creator_id=auth_harness.viewer_id)
    read_id, _ = await seed_key(auth_harness, creator_id=auth_harness.viewer_id)
    async with auth_harness.maker() as session:
        read_key = await session.get(ApiKey, read_id)
        read_key.scopes = ['catalog:read']
        channel = NotificationChannel(workspace_id=auth_harness.workspace_id, name='full-channel',
            channel_type='webhook', is_enabled=True, config_encrypted='encrypted', created_by_api_key_id=full_id)
        session.add(channel)
        await session.commit()
        channel_id = channel.id
    csrf, _ = await authenticated_login(auth_client)
    headers={'X-CSRF-Token':csrf}
    response = await auth_client.patch(f'{PREFIX}/team/{auth_harness.viewer_id}', headers=headers, json={'role':'admin'})
    assert response.status_code == 200, response.text
    async with auth_harness.maker() as session:
        full = await session.get(ApiKey, full_id)
        assert not full.is_active
        assert full.key_hash != __import__('app.security', fromlist=['hash_api_key']).hash_api_key(full_secret)
        assert (await session.get(ApiKey, read_id)).is_active
        assert not (await session.get(NotificationChannel, channel_id)).is_enabled
    assert (await auth_client.post(f'{PREFIX}/api-keys/{full_id}/enable',headers=headers)).status_code == 200
    async with auth_harness.client() as old_key_client:
        assert (await old_key_client.get(f'{PREFIX}/team',headers={'X-API-Key':full_secret})).status_code == 401

async def test_api_owned_rule_and_channel_controls_match_management_boundary(auth_client, auth_harness):
    key_id, _ = await seed_key(auth_harness, creator_id=auth_harness.owner_id)
    async with auth_harness.maker() as session:
        channel = NotificationChannel(workspace_id=auth_harness.workspace_id, name='external-only',
            channel_type='webhook', is_enabled=True, config_encrypted='must-not-be-decrypted',
            created_by_api_key_id=key_id)
        session.add(channel)
        await session.flush()
        rule = WatchRule(workspace_id=auth_harness.workspace_id, name='external-only',
            channel_ids=[channel.id], created_by_api_key_id=key_id)
        internal = WatchRule(workspace_id=auth_harness.workspace_id, name='internal-only')
        session.add_all([rule, internal])
        await session.commit()
        channel_id, rule_id, internal_id = channel.id, rule.id, internal.id
    csrf, _ = await authenticated_login(auth_client)
    headers = {'X-CSRF-Token': csrf}
    rules = {row['id']: row for row in (await auth_client.get(f'{PREFIX}/watch-rules')).json()}
    assert rules[rule_id]['created_by_api_key_id'] == key_id
    assert rules[internal_id]['created_by_api_key_id'] is None
    assert (await auth_client.patch(f'{PREFIX}/watch-rules/{rule_id}', headers=headers, json={'is_enabled':False})).status_code == 409
    assert (await auth_client.delete(f'{PREFIX}/watch-rules/{rule_id}', headers=headers)).status_code == 409
    # Must reject before decrypting configuration or attempting any network I/O.
    assert (await auth_client.post(f'{PREFIX}/channels/{channel_id}/test', headers=headers)).status_code == 409
    assert (await auth_client.patch(f'{PREFIX}/watch-rules/{internal_id}', headers=headers, json={'channel_ids':[channel_id]})).status_code == 422

async def test_management_patch_rejects_null_required_fields_without_mutating_data(auth_client, auth_harness):
    from app.models import SoftwareLibraryItem
    async with auth_harness.maker() as session:
        rule = WatchRule(workspace_id=auth_harness.workspace_id, name='preserve-rule')
        item = SoftwareLibraryItem(workspace_id=auth_harness.workspace_id, name='preserve-item', normalized_name='preserve-item')
        session.add_all([rule, item])
        await session.commit()
        rule_id, item_id = rule.id, item.id
    csrf, _ = await authenticated_login(auth_client)
    headers = {'X-CSRF-Token': csrf}
    cases = [
        (f'/watch-rules/{rule_id}', ['name','is_enabled','event_types','sources','keywords','categories','channel_ids']),
        (f'/library/items/{item_id}', ['name','aliases','tags','source_type','source_config','version_channel','check_interval_minutes','priority','is_enabled','notify_on_update']),
        ('/email-report/settings', ['is_enabled','smtp_host','smtp_port','smtp_use_ssl','smtp_username','sender','recipients','interval_hours','archive_days','subject_prefix']),
    ]
    for path, fields in cases:
        for field in fields:
            response = await auth_client.patch(f'{PREFIX}{path}', headers=headers, json={field:None})
            assert response.status_code == 422, (path,field,response.text)
    for path in (f'/watch-rules/{rule_id}', f'/library/items/{item_id}'):
        response = await auth_client.patch(f'{PREFIX}{path}', headers=headers, json={'name':'   '})
        assert response.status_code == 422
    # Legitimately nullable fields still support clearing their old value.
    response = await auth_client.patch(f'{PREFIX}/library/items/{item_id}', headers=headers, json={'publisher':None,'current_version':None})
    assert response.status_code == 200, response.text
    async with auth_harness.maker() as session:
        assert (await session.get(WatchRule,rule_id)).name == 'preserve-rule'
        assert (await session.get(SoftwareLibraryItem,item_id)).name == 'preserve-item'
