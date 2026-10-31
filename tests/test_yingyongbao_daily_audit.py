"""Adversarial workbook, archive recovery, HTTP authority and CSRF audits."""
# ruff: noqa: F811 - imported pytest fixtures are intentionally requested by name
import io
import zipfile

import pytest
from sqlalchemy import select
from test_open_api_v1 import auth_header, client, harness  # noqa: F401
from test_yingyongbao_daily_upload import xlsx_bytes

from app.models import ApiKey, User, UserRole
from app.security import hash_api_key
from app.services.yingyongbao_daily import archive_daily_workbook, parse_daily_workbook
from app.yingyongbao_api import router


def modify_sheet(content, transform, sheet="xl/worksheets/sheet2.xml"):
    result = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(content)) as source, zipfile.ZipFile(result, "w", zipfile.ZIP_DEFLATED) as dest:
        for name in source.namelist():
            raw = source.read(name)
            if name == sheet:
                raw = transform(raw.decode()).encode()
            dest.writestr(name, raw)
    return result.getvalue()


@pytest.mark.parametrize("transform,match", [
    (lambda s: s.replace('<sheetData>', '<dimension ref="A1:XFD1048576"/><sheetData>'), "最多九列"),
    (lambda s: s.replace('https://sj.qq.com/appdetail/com.example.daily','https://evil.example/app'), "URL与包名"),
    (lambda s: s.replace('今日有更新/升级','未知状态'), "未知核对结果"),
    (lambda s: s.replace('<t>2.0</t>','<t></t>'), "必须有版本"),
    (lambda s: s.replace('<c r="F2" t="inlineStr"><is><t>2.0</t></is></c>','<c r="F2" t="n"><v>1e309</v></c>'), "无限值"),
    (lambda s: s.replace('</worksheet>',''), "损坏"),
    (lambda s: '<!DOCTYPE worksheet [<!ENTITY sample "small">]>'+s, "损坏"),
])
def test_round_one_rejects_adversarial_workbooks(transform, match):
    with pytest.raises(ValueError, match=match):
        parse_daily_workbook(modify_sheet(xlsx_bytes(), transform))


def test_round_one_declared_full_count_must_match():
    def add_count(s):
        row = '<row r="3"><c r="A3" t="inlineStr"><is><t>原表行数</t></is></c><c r="B3" t="n"><v>9999</v></c></row>'
        return s.replace('</sheetData>', row+'</sheetData>')
    with pytest.raises(ValueError, match="行数不一致"):
        parse_daily_workbook(modify_sheet(xlsx_bytes(), add_count, "xl/worksheets/sheet1.xml"))


def test_round_two_atomic_archive_recovers_corruption_and_rejects_wrong_digest(tmp_path):
    payload = xlsx_bytes()
    workbook = parse_daily_workbook(payload)
    target = archive_daily_workbook(tmp_path, workbook, payload)
    assert target.read_bytes() == payload
    target.write_bytes(b'interrupted upload')
    assert archive_daily_workbook(tmp_path, workbook, payload).read_bytes() == payload
    assert not list(tmp_path.glob('*.tmp'))
    with pytest.raises(ValueError, match="摘要"):
        archive_daily_workbook(tmp_path, workbook, b'wrong data')
    assert target.read_bytes() == payload


@pytest.mark.asyncio
async def test_round_four_owner_csrf_and_non_owner_cannot_mutate_global_catalog(harness, client):
    harness.application.include_router(router)
    harness.settings.bootstrap_workspace_slug = 'open-api'
    csrf = await harness.login_owner(client)
    file = {'file': ('daily.xlsx', xlsx_bytes())}
    assert (await client.post('/api/v1/yingyongbao/imports', files=file)).status_code == 403
    assert (await client.post('/api/v1/yingyongbao/imports', files=file, headers={'X-CSRF-Token':'wrong'})).status_code == 403
    # Correct CSRF is still insufficient outside the deployment workspace.
    harness.settings.bootstrap_workspace_slug = 'different-deployment'
    assert (await client.post('/api/v1/yingyongbao/imports', files=file, headers={'X-CSRF-Token':csrf})).status_code == 403
    harness.settings.bootstrap_workspace_slug = 'open-api'
    key = await harness.seed_key(scopes=['full'])
    async with harness.maker() as session:
        api_key = await session.scalar(select(ApiKey).where(ApiKey.key_hash == hash_api_key(key)))
        api_key.created_by_user_id = harness.owner_id
        owner = await session.get(User, harness.owner_id)
        owner.role = UserRole.ADMIN
        await session.commit()
    assert (await client.post('/api/v1/yingyongbao/imports', files=file, headers=auth_header(key))).status_code == 403


@pytest.mark.asyncio
async def test_round_four_query_is_parameterized_and_cannot_change_catalog(harness, client):
    from app.models import StoreListing
    harness.application.include_router(router)
    key = await harness.seed_key(scopes=['catalog:read'])
    headers = auth_header(key)
    for parameter in ['huajun_id','package_name','import_id']:
        response = await client.get('/api/v1/open/yingyongbao',params={parameter:"' OR 1=1; DROP TABLE store_listings;--"},headers=headers)
        assert response.status_code in {200,404}
    async with harness.maker() as session:
        assert len((await session.scalars(select(StoreListing))).all()) == len(harness.listing_ids)
