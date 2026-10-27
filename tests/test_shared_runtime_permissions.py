"""Shared runtime mutations require the deployment workspace owner."""
import pytest
from uuid import uuid4
from test_auth_http_audit import (audit_password_hashes, auth_client, auth_harness,
    authenticated_login, PREFIX, PASSWORD, ADMIN_EMAIL, OTHER_EMAIL, VIEWER_EMAIL, VIEWER_PASSWORD)
from app.models import NotificationOutbox, NotificationStatus, TaskRecord, TaskStatus

async def make_rows(harness):
    async with harness.maker() as session:
        n = NotificationOutbox(workspace_id=None, channel='feishu', channel_key=str(uuid4()), status=NotificationStatus.DEAD)
        t = TaskRecord(workspace_id=None, task_type='test', subject='test', dedupe_key=str(uuid4()), status=TaskStatus.FAILED)
        c = TaskRecord(workspace_id=None, task_type='test', subject='test', dedupe_key=str(uuid4()), status=TaskStatus.QUEUED)
        own_n = NotificationOutbox(workspace_id=harness.workspace_id, channel='feishu', channel_key=str(uuid4()), status=NotificationStatus.DEAD)
        own_t = TaskRecord(workspace_id=harness.workspace_id, task_type='test', subject='test', dedupe_key=str(uuid4()), status=TaskStatus.FAILED)
        session.add_all([n,t,c,own_n,own_t]); await session.commit()
        return n.id,t.id,c.id,own_n.id,own_t.id

@pytest.mark.parametrize('email,password,allowed', [
    ('owner@example.com', PASSWORD, True), (ADMIN_EMAIL, PASSWORD, False),
    (OTHER_EMAIL, PASSWORD, False), (VIEWER_EMAIL, VIEWER_PASSWORD, False),
])
async def test_shared_actions_are_scoped_and_controls_match(auth_client, auth_harness, email, password, allowed):
    auth_harness.settings.bootstrap_workspace_slug = 'auth-audit'
    n,t,c,own_n,own_t = await make_rows(auth_harness)
    csrf,_ = await authenticated_login(auth_client,email,password)
    headers = {'X-CSRF-Token':csrf}
    notifications = {r['id']:r for r in (await auth_client.get(f'{PREFIX}/notifications')).json()}
    tasks = {r['id']:r for r in (await auth_client.get(f'{PREFIX}/tasks')).json()}
    assert notifications[n]['can_retry'] == allowed
    assert tasks[t]['can_operate'] == allowed
    assert tasks[c]['can_operate'] == allowed
    expected = 200 if allowed else 403
    for path in (f'notifications/{n}/retry',f'tasks/{t}/retry',f'tasks/{c}/cancel'):
        response = await auth_client.post(f'{PREFIX}/{path}',headers=headers)
        assert response.status_code == expected, (path,response.text)
    if email == ADMIN_EMAIL:
        assert notifications[own_n]['can_retry'] and tasks[own_t]['can_operate']
        assert (await auth_client.post(f'{PREFIX}/notifications/{own_n}/retry',headers=headers)).status_code == 200
        assert (await auth_client.post(f'{PREFIX}/tasks/{own_t}/retry',headers=headers)).status_code == 200
    if email == OTHER_EMAIL:
        assert own_n not in notifications and own_t not in tasks
        assert (await auth_client.post(f'{PREFIX}/notifications/{own_n}/retry',headers=headers)).status_code == 404
        assert (await auth_client.post(f'{PREFIX}/tasks/{own_t}/retry',headers=headers)).status_code == 404
