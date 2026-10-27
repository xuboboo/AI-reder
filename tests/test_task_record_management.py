"""Task record removal through the authenticated HTTP API."""
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select

from test_auth_http_audit import (
    ADMIN_EMAIL, PASSWORD, VIEWER_EMAIL, VIEWER_PASSWORD, PREFIX,
    audit_password_hashes, auth_client, auth_harness, authenticated_login,
)
from app.models import AuditLog, TaskRecord, TaskStatus
from app.tasks import create_task


async def seed_task(harness, status, workspace_id):
    async with harness.maker() as session:
        row = TaskRecord(workspace_id=workspace_id, task_type="test", subject="test",
                         dedupe_key=str(uuid4()), status=status)
        session.add(row)
        await session.commit()
        return row.id


@pytest.mark.parametrize("status", [TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELED])
async def test_hide_finished_task(auth_client, auth_harness, status):
    task_id = await seed_task(auth_harness, status, auth_harness.workspace_id)
    csrf, _ = await authenticated_login(auth_client, ADMIN_EMAIL, PASSWORD)
    listed = await auth_client.get(f"{PREFIX}/tasks")
    assert next(row for row in listed.json() if row['id'] == task_id)['workspace_id'] == auth_harness.workspace_id
    response = await auth_client.post(f"{PREFIX}/tasks/{task_id}/hide", headers={"X-CSRF-Token": csrf})
    assert response.status_code == 204, response.text
    async with auth_harness.maker() as session:
        task = await session.get(TaskRecord, task_id)
        assert task.hidden_at is not None
        same_task, created = await create_task(session, task_type="test", subject="test",
                                               dedupe_key=task.dedupe_key, payload={},
                                               workspace_id=auth_harness.workspace_id, max_attempts=1)
        assert same_task.id == task_id and created is False
        audit = await session.scalar(select(AuditLog).where(AuditLog.action == 'task.hidden'))
        assert audit.resource_id == task_id and audit.metadata_json['status'] == status.value
    assert all(row['id'] != task_id for row in (await auth_client.get(f"{PREFIX}/tasks")).json())


@pytest.mark.parametrize("status", [TaskStatus.QUEUED, TaskStatus.DISPATCHED, TaskStatus.RUNNING, TaskStatus.RETRY])
async def test_active_tasks_cannot_be_hidden(auth_client, auth_harness, status):
    task_id = await seed_task(auth_harness, status, auth_harness.workspace_id)
    csrf, _ = await authenticated_login(auth_client)
    response = await auth_client.post(f"{PREFIX}/tasks/{task_id}/hide", headers={"X-CSRF-Token": csrf})
    assert response.status_code == 409
    async with auth_harness.maker() as session:
        assert await session.get(TaskRecord, task_id) is not None


async def test_task_hide_is_scoped_and_requires_privilege_and_csrf(auth_client, auth_harness):
    foreign_id = await seed_task(auth_harness, TaskStatus.SUCCEEDED, auth_harness.other_workspace_id)
    shared_id = await seed_task(auth_harness, TaskStatus.SUCCEEDED, None)
    own_id = await seed_task(auth_harness, TaskStatus.SUCCEEDED, auth_harness.workspace_id)
    csrf, _ = await authenticated_login(auth_client)
    assert (await auth_client.post(f"{PREFIX}/tasks/{foreign_id}/hide", headers={"X-CSRF-Token": csrf})).status_code == 404
    assert (await auth_client.post(f"{PREFIX}/tasks/{shared_id}/hide", headers={"X-CSRF-Token": csrf})).status_code == 404
    assert (await auth_client.post(f"{PREFIX}/tasks/{own_id}/hide")).status_code == 403
    async with auth_harness.client() as viewer:
        viewer_csrf, _ = await authenticated_login(viewer, VIEWER_EMAIL, VIEWER_PASSWORD)
        assert (await viewer.post(f"{PREFIX}/tasks/{own_id}/hide", headers={"X-CSRF-Token": viewer_csrf})).status_code == 403

@pytest.mark.parametrize("status", [TaskStatus.RUNNING, TaskStatus.SUCCEEDED, TaskStatus.CANCELED, TaskStatus.QUEUED, TaskStatus.DISPATCHED])
async def test_retry_rejects_nonretryable_tasks(auth_client, auth_harness, status):
    task_id = await seed_task(auth_harness, status, auth_harness.workspace_id)
    csrf, _ = await authenticated_login(auth_client)
    response = await auth_client.post(f"{PREFIX}/tasks/{task_id}/retry", headers={"X-CSRF-Token": csrf})
    assert response.status_code == 409
    async with auth_harness.maker() as session:
        assert (await session.get(TaskRecord, task_id)).status == status


@pytest.mark.parametrize("status", [TaskStatus.RUNNING, TaskStatus.SUCCEEDED, TaskStatus.FAILED, TaskStatus.CANCELED])
async def test_cancel_rejects_started_or_finished_tasks(auth_client, auth_harness, status):
    task_id = await seed_task(auth_harness, status, auth_harness.workspace_id)
    csrf, _ = await authenticated_login(auth_client)
    response = await auth_client.post(f"{PREFIX}/tasks/{task_id}/cancel", headers={"X-CSRF-Token": csrf})
    assert response.status_code == 409
    async with auth_harness.maker() as session:
        assert (await session.get(TaskRecord, task_id)).status == status


@pytest.mark.parametrize("action,status", [("retry", TaskStatus.FAILED), ("retry", TaskStatus.RETRY), ("cancel", TaskStatus.QUEUED), ("cancel", TaskStatus.DISPATCHED), ("cancel", TaskStatus.RETRY)])
async def test_valid_task_transition(auth_client, auth_harness, action, status):
    task_id = await seed_task(auth_harness, status, auth_harness.workspace_id)
    csrf, _ = await authenticated_login(auth_client)
    response = await auth_client.post(f"{PREFIX}/tasks/{task_id}/{action}", headers={"X-CSRF-Token": csrf})
    assert response.status_code == 200, response.text
    async with auth_harness.maker() as session:
        assert (await session.get(TaskRecord, task_id)).status == (TaskStatus.RETRY if action == 'retry' else TaskStatus.CANCELED)

async def test_restore_hidden_task(auth_client, auth_harness):
    task_id = await seed_task(auth_harness, TaskStatus.FAILED, auth_harness.workspace_id)
    csrf, _ = await authenticated_login(auth_client)
    headers = {"X-CSRF-Token": csrf}
    assert (await auth_client.post(f"{PREFIX}/tasks/{task_id}/hide", headers=headers)).status_code == 204
    visible = (await auth_client.get(f"{PREFIX}/tasks")).json()
    assert all(row['id'] != task_id for row in visible)
    included = (await auth_client.get(f"{PREFIX}/tasks?include_hidden=true")).json()
    assert next(row for row in included if row['id'] == task_id)['hidden_at']
    assert (await auth_client.post(f"{PREFIX}/tasks/{task_id}/retry", headers=headers)).status_code == 409
    async with auth_harness.client() as viewer:
        viewer_csrf, _ = await authenticated_login(viewer, VIEWER_EMAIL, VIEWER_PASSWORD)
        assert (await viewer.post(f"{PREFIX}/tasks/{task_id}/restore", headers={"X-CSRF-Token": viewer_csrf})).status_code == 403
    assert (await auth_client.post(f"{PREFIX}/tasks/{task_id}/restore")).status_code == 403
    assert (await auth_client.post(f"{PREFIX}/tasks/{task_id}/restore", headers=headers)).status_code == 204
    assert next(row for row in (await auth_client.get(f"{PREFIX}/tasks")).json() if row['id'] == task_id)['hidden_at'] is None
    assert (await auth_client.post(f"{PREFIX}/tasks/{task_id}/restore", headers=headers)).status_code == 404
    async with auth_harness.maker() as session:
        assert (await session.scalar(select(AuditLog).where(AuditLog.action == 'task.restored'))).resource_id == task_id

async def test_task_pagination_hidden_filter_and_active_count(auth_client, auth_harness):
    ids = [await seed_task(auth_harness, TaskStatus.SUCCEEDED, auth_harness.workspace_id) for _ in range(4)]
    await seed_task(auth_harness, TaskStatus.RUNNING, auth_harness.workspace_id)
    await seed_task(auth_harness, TaskStatus.QUEUED, auth_harness.other_workspace_id)
    csrf, _ = await authenticated_login(auth_client)
    headers = {"X-CSRF-Token": csrf}
    assert (await auth_client.post(f"{PREFIX}/tasks/{ids[0]}/hide", headers=headers)).status_code == 204
    first = (await auth_client.get(f"{PREFIX}/tasks?limit=2&offset=0")).json()
    second = (await auth_client.get(f"{PREFIX}/tasks?limit=2&offset=2")).json()
    assert len(first) == len(second) == 2
    assert not ({row['id'] for row in first} & {row['id'] for row in second})
    hidden = (await auth_client.get(f"{PREFIX}/tasks?hidden_only=true")).json()
    assert [row['id'] for row in hidden] == [ids[0]]
    summary = await auth_client.get(f"{PREFIX}/tasks/summary")
    assert summary.status_code == 200 and summary.json()['active'] == 1

async def test_artifact_task_retry_is_routed_through_quality_page(auth_client, auth_harness):
    task_id = await seed_task(auth_harness, TaskStatus.FAILED, auth_harness.workspace_id)
    async with auth_harness.maker() as session:
        row = await session.get(TaskRecord, task_id)
        row.task_type = 'artifact.verify'
        await session.commit()
    csrf, _ = await authenticated_login(auth_client)
    response = await auth_client.post(f"{PREFIX}/tasks/{task_id}/retry", headers={"X-CSRF-Token": csrf})
    assert response.status_code == 409 and '质量' in response.json()['detail']
    async with auth_harness.maker() as session:
        assert (await session.get(TaskRecord, task_id)).status == TaskStatus.FAILED

async def test_retry_import_task_restores_hidden_batch(auth_client, auth_harness):
    from app.models import ImportBatch, ImportStatus
    task_id = await seed_task(auth_harness, TaskStatus.FAILED, auth_harness.workspace_id)
    async with auth_harness.maker() as session:
        batch = ImportBatch(workspace_id=auth_harness.workspace_id, filename='fixture.csv',
                            storage_path='fixture.csv', sha256='x'*64, status=ImportStatus.FAILED,
                            hidden_at=datetime.now(timezone.utc))
        session.add(batch)
        await session.flush()
        task = await session.get(TaskRecord, task_id)
        task.task_type = 'library.import'
        task.payload_json = {'import_batch_id': batch.id}
        batch_id = batch.id
        await session.commit()
    csrf, _ = await authenticated_login(auth_client)
    response = await auth_client.post(f"{PREFIX}/tasks/{task_id}/retry", headers={"X-CSRF-Token": csrf})
    assert response.status_code == 200, response.text
    async with auth_harness.maker() as session:
        assert (await session.get(ImportBatch, batch_id)).hidden_at is None
