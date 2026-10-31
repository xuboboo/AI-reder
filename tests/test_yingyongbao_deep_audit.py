"""New fault-path probes against current source, independent of old results."""
# ruff: noqa: F811 - pytest fixture imports are intentionally requested by name
import asyncio
import struct
from datetime import timedelta

import pytest


from sqlalchemy import select
from test_open_api_v1 import auth_header, client, harness  # noqa: F401
from test_yingyongbao_daily import DAY, record, seed, workbook
from test_yingyongbao_daily_audit import modify_sheet
from test_yingyongbao_daily_upload import xlsx_bytes

from app.collectors.base import CollectedItem
from app.models import DiscoveryEvent, StoreListing, YingyongbaoCheck, YingyongbaoImport
from app.services import collector_runner as runner
from app.services.yingyongbao_daily import import_daily_workbook, parse_daily_workbook
from app.yingyongbao_api import router


@pytest.mark.parametrize('status', ['failed', 'unavailable'])
@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('stored_version', ['2.0', '2.0.0'])
@pytest.mark.asyncio
async def test_failed_daily_check_must_not_erase_the_existing_manual_baseline(db_session, monkeypatch, status, legacy, stored_version):
    await seed(db_session)
    await import_daily_workbook(db_session, workbook([record()]), 'good.xlsx')
    await db_session.commit()
    listing = await db_session.scalar(select(StoreListing))
    listing.version_claimed = stored_version
    if legacy:
        listing.raw_metadata = {k:v for k,v in listing.raw_metadata.items() if k!='manual_daily_version_baseline'}
    await db_session.commit()
    await import_daily_workbook(db_session,
        workbook([record(version=None, baseline='2.0', status=status)], DAY+timedelta(days=1)), 'failed.xlsx')
    await db_session.commit()
    async def no_notify(*args, **kwargs):
        return 0
    monkeypatch.setattr(runner, 'enqueue_event_notifications', no_notify)
    observation = CollectedItem(source='yingyongbao', store_item_id='com.example.app', name='测试应用',
        version_claimed='3.0.0', detail_url='https://sj.qq.com/appdetail/com.example.app',
        raw_metadata={'detail_verified':True})
    await runner._upsert_item(db_session, observation, notify=True)
    await runner._upsert_item(db_session, observation, notify=True)
    events = (await db_session.scalars(select(DiscoveryEvent).where(DiscoveryEvent.new_version=='3.0.0'))).all()
    assert len(events)==1
    assert events[0].old_version==stored_version


@pytest.mark.parametrize('left,right,expected', [('v2.0','2',True),('3.6pe','3.6pf',False),(None,None,False)])
def test_baseline_equivalence_preserves_padding_but_not_distinct_custom_suffixes(left,right,expected):
    from app.algorithms.versions import versions_equal
    assert versions_equal(left,right) is expected


@pytest.mark.asyncio
async def test_failure_without_prior_manual_version_does_not_fabricate_a_baseline(db_session):
    await seed(db_session)
    listing = StoreListing(source='yingyongbao',store_item_id='com.example.app',name='app',
        normalized_name='app',version_claimed='2.0',content_fingerprint='initial',raw_metadata={})
    db_session.add(listing)
    await db_session.commit()
    await import_daily_workbook(db_session,workbook([record(version=None,status='failed')]),'failed.xlsx')
    await db_session.commit()
    item = CollectedItem(source='yingyongbao',store_item_id='com.example.app',name='app',
        version_claimed='3.0',raw_metadata={'detail_verified':True})
    assert runner._first_build_reveal(item, listing)
    assert not listing.raw_metadata.get('manual_daily_version_baseline')


def test_unknown_zip_compression_is_a_validation_error():
    raw = bytearray(xlsx_bytes())
    local = raw.index(b'PK\x03\x04')
    central = raw.index(b'PK\x01\x02')
    struct.pack_into('<H', raw, local+8, 99)
    struct.pack_into('<H', raw, central+10, 99)
    with pytest.raises(ValueError):
        parse_daily_workbook(bytes(raw))


def test_invalid_package_metadata_xml_is_a_validation_error():
    damaged = modify_sheet(xlsx_bytes(), lambda s:s.replace('</Types>', ''), '[Content_Types].xml')
    with pytest.raises(ValueError):
        parse_daily_workbook(damaged)


def test_corrupt_deflate_stream_is_a_validation_error():
    raw = bytearray(xlsx_bytes())
    name_length, extra_length = struct.unpack_from('<HH',raw,26)
    offset = 30+name_length+extra_length
    raw[offset:offset+3] = b'\xff\xff\xff'
    with pytest.raises(ValueError):
        parse_daily_workbook(bytes(raw))


def test_encrypted_archive_is_a_validation_error():
    raw = bytearray(xlsx_bytes())
    local, central = raw.index(b'PK\x03\x04'), raw.index(b'PK\x01\x02')
    struct.pack_into('<H',raw,local+6,1)
    struct.pack_into('<H',raw,central+8,1)
    with pytest.raises(ValueError):
        parse_daily_workbook(bytes(raw))


def test_archive_replace_failure_preserves_previous_file_and_cleans_temp(tmp_path, monkeypatch):
    from app.services import yingyongbao_daily
    payload = xlsx_bytes()
    source = parse_daily_workbook(payload)
    target = tmp_path/(source.sha256+'.xlsx')
    target.write_bytes(b'prior incomplete archive')
    def broken_replace(*args):
        raise OSError('injected storage failure')
    monkeypatch.setattr(yingyongbao_daily.os,'replace',broken_replace)
    with pytest.raises(OSError, match='injected'):
        yingyongbao_daily.archive_daily_workbook(tmp_path,source,payload)
    assert target.read_bytes()==b'prior incomplete archive'
    assert not list(tmp_path.glob('*.tmp'))


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel', [False, True])
async def test_http_failure_after_flush_rolls_back_the_entire_import(harness, client, monkeypatch, cancel):
    from app import yingyongbao_api
    harness.application.include_router(router)
    harness.settings.bootstrap_workspace_slug='open-api'
    key = await harness.seed_key(scopes=['full'])
    original = yingyongbao_api.import_daily_workbook
    reached = asyncio.Event()
    async def injected(*args, **kwargs):
        await original(*args, **kwargs)
        reached.set()
        if cancel:
            await asyncio.Event().wait()
        raise RuntimeError('injected failure before commit')
    monkeypatch.setattr(yingyongbao_api,'import_daily_workbook',injected)
    pending = asyncio.create_task(client.post('/api/v1/yingyongbao/imports',
        files={'file':('valid.xlsx',xlsx_bytes())},headers=auth_header(key)))
    if cancel:
        await asyncio.wait_for(reached.wait(),timeout=10)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    else:
        with pytest.raises(RuntimeError,match='before commit'):
            await pending
    async with harness.maker() as session:
        assert not (await session.scalars(select(YingyongbaoImport))).all()
        assert not (await session.scalars(select(YingyongbaoCheck))).all()
        assert not (await session.scalars(select(StoreListing).where(StoreListing.source=='yingyongbao'))).all()
        assert not (await session.scalars(select(DiscoveryEvent).where(DiscoveryEvent.manual_import_id.is_not(None)))).all()


@pytest.mark.asyncio
@pytest.mark.parametrize('check_date', ['0001-01-01', '9999-12-31'])
async def test_extreme_date_query_must_not_raise_server_error(harness, client, check_date):
    harness.application.include_router(router)
    key = await harness.seed_key(scopes=['catalog:read'])
    response = await client.get('/api/v1/open/yingyongbao',params={'check_date':check_date},headers=auth_header(key))
    assert response.status_code in {200,422}


@pytest.fixture(autouse=True)
def enable_legacy_automatic_unit_paths(monkeypatch):
    """Exercise the dormant automatic algorithm explicitly; production defaults to manual only."""
    from app.services import collector_runner
    monkeypatch.setattr(collector_runner, "settings", collector_runner.settings.model_copy(
        update={"yingyongbao_manual_import_only": False}))
