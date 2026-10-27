"""Workspace-scoped hiding preserves historical evidence and active work."""
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select
from test_auth_http_audit import (audit_password_hashes, auth_client, auth_harness,
                                  authenticated_login, PREFIX, VIEWER_EMAIL, VIEWER_PASSWORD)
from app.models import (ArtifactStatus, ArtifactVerification, AuditLog, EmailReportLog,
                        ImportBatch, ImportStatus, MonitoringCheck, NotificationOutbox,
                        NotificationHiddenRecord, NotificationStatus, ReviewStatus,
                        SoftwareLibraryItem, UpdateReviewCase)


async def seed(harness):
    harness.settings.bootstrap_workspace_slug = "auth-audit"
    from app import quality_api
    harness.application.include_router(quality_api.router)
    async with harness.maker() as session:
        now = datetime.now(timezone.utc)
        item = SoftwareLibraryItem(workspace_id=harness.workspace_id, name='Example', normalized_name='example')
        session.add(item); await session.flush()
        check = MonitoringCheck(workspace_id=harness.workspace_id, library_item_id=item.id)
        session.add(check); await session.flush()
        rows = {
            'review': UpdateReviewCase(workspace_id=harness.workspace_id, library_item_id=item.id, check_id=check.id, status=ReviewStatus.APPROVED, proposed_version='1.0'),
            'artifact': ArtifactVerification(workspace_id=harness.workspace_id, url='https://example.com/file', status=ArtifactStatus.FAILED),
            'import': ImportBatch(workspace_id=harness.workspace_id, filename='test.csv', storage_path='test.csv', sha256='a'*64, status=ImportStatus.SUCCEEDED),
            'email': EmailReportLog(workspace_id=harness.workspace_id, status='sent', window_start=now, window_end=now),
            'notification': NotificationOutbox(workspace_id=None, channel='feishu', channel_key='test', status=NotificationStatus.SENT),
            'active_notification': NotificationOutbox(workspace_id=harness.workspace_id, channel='feishu', channel_key='active', status=NotificationStatus.SENDING),
            'active_import': ImportBatch(workspace_id=harness.workspace_id, filename='active.csv', storage_path='active.csv', sha256='b'*64, status=ImportStatus.PROCESSING),
            'active_review': UpdateReviewCase(workspace_id=harness.workspace_id, library_item_id=item.id, check_id=str(uuid4()), status=ReviewStatus.PENDING, proposed_version='2.0'),
            'active_artifact': ArtifactVerification(workspace_id=harness.workspace_id, url='https://example.com/active', status=ArtifactStatus.DOWNLOADING),
        }
        active_check = MonitoringCheck(id=rows['active_review'].check_id, workspace_id=harness.workspace_id, library_item_id=item.id)
        session.add(active_check); await session.flush()
        session.add_all(rows.values()); await session.commit()
        return {key: value.id for key, value in rows.items()}


@pytest.mark.parametrize('kind,path', [('import','library/imports'), ('email','email-report/logs'),
                                      ('review','quality/reviews'), ('artifact','quality/artifacts'),
                                      ('notification','notifications')])
async def test_hide_and_restore_history(auth_client, auth_harness, kind, path):
    ids = await seed(auth_harness)
    csrf, _ = await authenticated_login(auth_client)
    headers = {'X-CSRF-Token': csrf}
    target = ids[kind]
    url = f'{PREFIX}/{path}/{target}'
    result = await auth_client.post(url+'/hide', headers=headers)
    assert result.status_code == 204, result.text
    visible = await auth_client.get(f'{PREFIX}/{path}')
    assert visible.status_code == 200, visible.text
    assert target not in [row['id'] for row in visible.json()]
    hidden = await auth_client.get(f'{PREFIX}/{path}?hidden_only=true')
    assert target in [row['id'] for row in hidden.json()]
    async with auth_harness.maker() as session:
        model = {'import': ImportBatch, 'email': EmailReportLog, 'review': UpdateReviewCase, 'artifact': ArtifactVerification, 'notification': NotificationOutbox}[kind]
        assert await session.get(model, target) is not None
    result = await auth_client.post(url+'/restore', headers=headers)
    assert result.status_code == 204, result.text
    visible = await auth_client.get(f'{PREFIX}/{path}')
    assert target in [row['id'] for row in visible.json()]
    async with auth_harness.maker() as session:
        audit = (await session.scalars(select(AuditLog).where(AuditLog.resource_id == target))).all()
        assert any(row.action.endswith('_hidden') or row.action.endswith('.hidden') for row in audit)
        assert any(row.action.endswith('_restored') or row.action.endswith('.restored') for row in audit)


@pytest.mark.parametrize('kind,path', [('active_import','library/imports'), ('active_review','quality/reviews'),
                                      ('active_artifact','quality/artifacts'), ('active_notification','notifications')])
async def test_cannot_hide_active_work(auth_client, auth_harness, kind, path):
    ids = await seed(auth_harness)
    csrf, _ = await authenticated_login(auth_client)
    response = await auth_client.post(f'{PREFIX}/{path}/{ids[kind]}/hide', headers={'X-CSRF-Token': csrf})
    assert response.status_code == 409, response.text


async def test_shared_notification_visibility_is_per_workspace(auth_client, auth_harness):
    ids = await seed(auth_harness)
    csrf, _ = await authenticated_login(auth_client)
    response = await auth_client.post(f"{PREFIX}/notifications/{ids['notification']}/hide", headers={'X-CSRF-Token': csrf})
    assert response.status_code == 204
    async with auth_harness.maker() as session:
        from app.models import User
        from app.api import list_notifications
        user = await session.get(User, auth_harness.other_id)
        rows = await list_notifications(user=user, session=session, status_filter=None, channel=None, limit=100, offset=0, include_hidden=False, hidden_only=False, settings=auth_harness.settings)
        assert ids['notification'] in [row.id for row in rows]
        assert (await session.get(NotificationOutbox, ids['notification'])).status == NotificationStatus.SENT
        assert await session.get(NotificationHiddenRecord, (auth_harness.workspace_id, ids['notification'])) is not None


@pytest.mark.parametrize('status,expected', [(NotificationStatus.SENDING,409), (NotificationStatus.SENT,409),
                                            (NotificationStatus.PENDING,409), (NotificationStatus.DEAD,200),
                                            (NotificationStatus.RETRY,200)])
async def test_retry_notifications_only_when_allowed(auth_client, auth_harness, status, expected):
    ids = await seed(auth_harness)
    async with auth_harness.maker() as session:
        row = await session.get(NotificationOutbox, ids['notification']); row.status = status
        await session.commit()
    csrf, _ = await authenticated_login(auth_client)
    response = await auth_client.post(f"{PREFIX}/notifications/{ids['notification']}/retry", headers={'X-CSRF-Token': csrf})
    assert response.status_code == expected, response.text
    async with auth_harness.maker() as session:
        row = await session.get(NotificationOutbox, ids['notification'])
        assert row.status == (NotificationStatus.PENDING if expected == 200 else status)


async def test_visibility_actions_require_csrf_and_roles(auth_client, auth_harness):
    ids = await seed(auth_harness)
    await authenticated_login(auth_client)
    url = f"{PREFIX}/library/imports/{ids['import']}/hide"
    assert (await auth_client.post(url)).status_code == 403
    async with auth_harness.client() as viewer:
        csrf, _ = await authenticated_login(viewer, VIEWER_EMAIL, VIEWER_PASSWORD)
        assert (await viewer.post(url, headers={'X-CSRF-Token': csrf})).status_code == 403

async def test_retried_shared_notification_keeps_other_workspace_preference(auth_client, auth_harness):
    from app.api import list_notifications
    from app.models import User
    ids = await seed(auth_harness)
    target = ids['notification']
    async with auth_harness.maker() as session:
        row = await session.get(NotificationOutbox, target)
        row.status = NotificationStatus.DEAD
        session.add_all([NotificationHiddenRecord(workspace_id=auth_harness.workspace_id, notification_id=target),
                         NotificationHiddenRecord(workspace_id=auth_harness.other_workspace_id, notification_id=target)])
        await session.commit()
    csrf, _ = await authenticated_login(auth_client)
    assert (await auth_client.post(f'{PREFIX}/notifications/{target}/retry', headers={'X-CSRF-Token': csrf})).status_code == 200
    async with auth_harness.maker() as session:
        assert await session.get(NotificationHiddenRecord, (auth_harness.workspace_id, target)) is None
        assert await session.get(NotificationHiddenRecord, (auth_harness.other_workspace_id, target)) is not None
        other = await session.get(User, auth_harness.other_id)
        kwargs = dict(user=other, session=session, status_filter=None, channel=None, limit=100, offset=0, include_hidden=False, hidden_only=False, settings=auth_harness.settings)
        assert target in [row.id for row in await list_notifications(**kwargs)]
        row = await session.get(NotificationOutbox, target); row.status = NotificationStatus.SENT
        await session.commit()
        assert target not in [row.id for row in await list_notifications(**kwargs)]


@pytest.mark.parametrize('path,kind', [('library/imports','import'), ('email-report/logs','email'),
                                      ('quality/reviews','review'), ('quality/artifacts','artifact'),
                                      ('notifications','notification')])
async def test_history_cannot_be_changed_from_other_workspace(auth_client, auth_harness, path, kind):
    from app.models import User, UserRole
    ids = await seed(auth_harness)
    csrf, _ = await authenticated_login(auth_client)
    async with auth_harness.maker() as session:
        if kind == 'notification':
            row = await session.get(NotificationOutbox, ids[kind])
        elif kind == 'import':
            row = await session.get(ImportBatch, ids[kind])
        elif kind == 'email':
            row = await session.get(EmailReportLog, ids[kind])
        elif kind == 'review':
            row = await session.get(UpdateReviewCase, ids[kind])
        else:
            row = await session.get(ArtifactVerification, ids[kind])
        row.workspace_id = auth_harness.other_workspace_id
        await session.commit()
    for op in ('hide','restore'):
        response = await auth_client.post(f'{PREFIX}/{path}/{ids[kind]}/{op}', headers={'X-CSRF-Token': csrf})
        assert response.status_code == 404, response.text

@pytest.mark.parametrize('status,signature,expected', [
    (ArtifactStatus.QUEUED, None, 409), (ArtifactStatus.DOWNLOADING, 'unsupported_platform', 409),
    (ArtifactStatus.VERIFIED, 'valid', 409), (ArtifactStatus.FAILED, None, 200),
    (ArtifactStatus.VERIFIED, 'unsupported_platform', 200),
])
async def test_artifact_retry_requires_terminal_retryable_state(auth_client, auth_harness, status, signature, expected):
    from app.models import TaskRecord
    ids = await seed(auth_harness)
    target = ids['artifact']
    async with auth_harness.maker() as session:
        row = await session.get(ArtifactVerification, target); row.status = status; row.signature_status = signature
        await session.commit()
    csrf, _ = await authenticated_login(auth_client)
    response = await auth_client.post(f'{PREFIX}/quality/artifacts/{target}/retry', headers={'X-CSRF-Token': csrf})
    assert response.status_code == expected, response.text
    async with auth_harness.maker() as session:
        row = await session.get(ArtifactVerification, target)
        assert row.status == (ArtifactStatus.QUEUED if expected == 200 else status)
        if expected == 200:
            assert await session.get(TaskRecord, row.task_id) is not None
        else:
            assert row.task_id is None


@pytest.mark.parametrize('kind,path', [('import','library/imports'), ('email','email-report/logs'),
                                      ('review','quality/reviews'), ('artifact','quality/artifacts'),
                                      ('notification','notifications')])
async def test_history_pagination(auth_client, auth_harness, kind, path):
    ids = await seed(auth_harness)
    if kind == 'email':
        async with auth_harness.maker() as session:
            now = datetime.now(timezone.utc)
            session.add(EmailReportLog(workspace_id=auth_harness.workspace_id, status='failed', window_start=now, window_end=now))
            await session.commit()
    await authenticated_login(auth_client)
    first = await auth_client.get(f'{PREFIX}/{path}?limit=1&offset=0')
    second = await auth_client.get(f'{PREFIX}/{path}?limit=1&offset=1')
    assert first.status_code == second.status_code == 200
    a, b = first.json(), second.json()
    assert len(a) == len(b) == 1 and a[0]['id'] != b[0]['id']
    invalid = await auth_client.get(f'{PREFIX}/{path}?offset=-1')
    assert invalid.status_code == 422

@pytest.mark.parametrize('task_status', ['queued','dispatched','running','retry'])
async def test_artifact_retry_waits_for_existing_task(auth_client, auth_harness, task_status):
    from app.models import TaskRecord, TaskStatus
    ids = await seed(auth_harness)
    async with auth_harness.maker() as session:
        task = TaskRecord(workspace_id=auth_harness.workspace_id, task_type='artifact.verify',
                          subject='test', dedupe_key=str(uuid4()), status=TaskStatus(task_status))
        session.add(task); await session.flush()
        row = await session.get(ArtifactVerification, ids['artifact']); row.task_id = task.id
        await session.commit()
        task_id = task.id
    csrf, _ = await authenticated_login(auth_client)
    response = await auth_client.post(f"{PREFIX}/quality/artifacts/{ids['artifact']}/retry", headers={'X-CSRF-Token': csrf})
    assert response.status_code == 409, response.text
    async with auth_harness.maker() as session:
        row = await session.get(ArtifactVerification, ids['artifact'])
        assert row.task_id == task_id and row.status == ArtifactStatus.FAILED

@pytest.mark.parametrize('kind,path', [('import','library/imports'), ('artifact','quality/artifacts')])
@pytest.mark.parametrize('state', ['queued','dispatched','running','retry'])
async def test_history_not_hidden_while_associated_task_active(auth_client, auth_harness, kind, path, state):
    from app.models import TaskRecord, TaskStatus
    ids = await seed(auth_harness)
    target = ids[kind]
    async with auth_harness.maker() as session:
        task = TaskRecord(workspace_id=auth_harness.workspace_id, task_type='artifact.verify' if kind=='artifact' else 'library.import',
                          subject='test', dedupe_key=f'import:{target}' if kind=='import' else str(uuid4()), status=TaskStatus(state))
        session.add(task); await session.flush()
        row = await session.get(ImportBatch if kind=='import' else ArtifactVerification, target)
        if kind=='artifact': row.task_id = task.id
        row.status = ImportStatus.FAILED if kind=='import' else ArtifactStatus.FAILED
        await session.commit()
    csrf, _ = await authenticated_login(auth_client)
    response = await auth_client.post(f'{PREFIX}/{path}/{target}/hide', headers={'X-CSRF-Token': csrf})
    assert response.status_code == 409, response.text
    async with auth_harness.maker() as session:
        row = await session.get(ImportBatch if kind=='import' else ArtifactVerification, target)
        row.hidden_at = datetime.now(timezone.utc)
        await session.commit()
    visible = await auth_client.get(f'{PREFIX}/{path}')
    matching = [row for row in visible.json() if row['id'] == target]
    assert len(matching) == 1 and matching[0]['active_task'] is True
    hidden = await auth_client.get(f'{PREFIX}/{path}?hidden_only=true')
    assert target not in [row['id'] for row in hidden.json()]

async def test_rapid_distinct_artifact_retries_never_reuse_finished_task(auth_client, auth_harness, monkeypatch):
    from app import quality_api
    from app.models import TaskRecord, TaskStatus
    ids = await seed(auth_harness)
    monkeypatch.setattr(quality_api, 'utcnow', lambda: datetime(2026, 10, 27, tzinfo=timezone.utc))
    csrf, _ = await authenticated_login(auth_client)
    url = f"{PREFIX}/quality/artifacts/{ids['artifact']}/retry"
    first = await auth_client.post(url, headers={'X-CSRF-Token': csrf})
    assert first.status_code == 200, first.text
    async with auth_harness.maker() as session:
        task = await session.get(TaskRecord, first.json()['task_id']); task.status = TaskStatus.FAILED
        artifact = await session.get(ArtifactVerification, ids['artifact']); artifact.status = ArtifactStatus.FAILED
        await session.commit()
    second = await auth_client.post(url, headers={'X-CSRF-Token': csrf})
    assert second.status_code == 200, second.text
    assert second.json()['task_id'] != first.json()['task_id']
