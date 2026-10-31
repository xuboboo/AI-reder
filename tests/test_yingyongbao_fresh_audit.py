"""Fresh adversarial review: evidence comes from current code and isolated DBs."""
from datetime import timedelta
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker
from test_yingyongbao_daily import DAY, record, seed, workbook
from test_yingyongbao_daily_audit import modify_sheet
from test_yingyongbao_daily_upload import xlsx_bytes

from alembic import command
from app.config import get_settings
from app.models import StoreListing
from app.services.yingyongbao_daily import import_daily_workbook, parse_daily_workbook


def test_underreported_dimensions_must_not_drop_real_rows():
    def inject(xml):
        second = xml[xml.index('<row r="2">'):xml.index('</sheetData>')]
        second = second.replace('r="2"', 'r="3"').replace('2"', '3"').replace('<t>1</t>', '<t>2</t>')
        return xml.replace('<sheetData>', '<dimension ref="A1:I2"/><sheetData>').replace('</sheetData>', second+'</sheetData>')
    parsed = parse_daily_workbook(modify_sheet(xlsx_bytes(), inject))
    assert len(parsed.rows) == 2
    assert {r['huajun_id'] for r in parsed.rows} == {'1','2'}


def test_conflicting_package_baselines_cannot_fabricate_one_old_version():
    def inject(xml):
        second = xml[xml.index('<row r="2">'):xml.index('</sheetData>')]
        second = second.replace('r="2"', 'r="3"').replace('2"', '3"').replace('<t>1</t>', '<t>2</t>')
        second = second.replace('<t>1.0</t>', '<t>3.0</t>')
        return xml.replace('</sheetData>', second+'</sheetData>')
    with pytest.raises(ValueError, match='冲突'):
        parse_daily_workbook(modify_sheet(xlsx_bytes(), inject))


@pytest.mark.parametrize('column,value', [('F','2.0'), ('G','1.0')])
def test_numeric_version_cells_are_not_silently_truncated(column, value):
    original = f'<c r="{column}2" t="inlineStr"><is><t>{value}</t></is></c>'
    numeric = f'<c r="{column}2" t="n"><v>{value}</v></c>'
    with pytest.raises(ValueError, match='版本号必须使用文本'):
        parse_daily_workbook(modify_sheet(xlsx_bytes(), lambda xml: xml.replace(original, numeric)))


@pytest.mark.asyncio
async def test_oversized_multipart_is_rejected_before_body_read_or_auth_database():
    from fastapi import FastAPI

    from app.yingyongbao_api import router
    application = FastAPI()
    application.include_router(router)
    messages = []
    async def receive():
        raise AssertionError('oversized body must not be consumed')
    async def send(message):
        messages.append(message)
    scope = {'type':'http','method':'POST','path':'/api/v1/yingyongbao/imports',
        'raw_path':b'/api/v1/yingyongbao/imports','query_string':b'', 'root_path':'',
        'scheme':'http','http_version':'1.1','client':('127.0.0.1',1),'server':('test',80),
        'headers':[(b'content-type',b'multipart/form-data; boundary=audit'),(b'content-length',b'999999999')]}
    await application(scope, receive, send)
    assert next(m['status'] for m in messages if m['type']=='http.response.start') == 413


@pytest.mark.asyncio
@pytest.mark.parametrize('declared', [None, b'1'])
async def test_streaming_upload_cap_does_not_trust_declared_length(monkeypatch, declared):
    from fastapi import FastAPI

    from app import yingyongbao_api
    monkeypatch.setattr(yingyongbao_api, 'MAX_MULTIPART_BYTES', 32)
    app = FastAPI()
    app.include_router(yingyongbao_api.router)
    messages = []
    headers = [(b'content-type', b'multipart/form-data; boundary=audit')]
    if declared is not None:
        headers.append((b'content-length', declared))
    scope = {'type':'http','method':'POST','path':'/api/v1/yingyongbao/imports',
        'raw_path':b'/api/v1/yingyongbao/imports','query_string':b'', 'root_path':'',
        'scheme':'http','http_version':'1.1','client':('127.0.0.1',1),'server':('test',80),'headers':headers}
    async def receive():
        return {'type':'http.request','body':b'x'*33,'more_body':False}
    async def send(message):
        messages.append(message)
    await app(scope, receive, send)
    assert next(m['status'] for m in messages if m['type']=='http.response.start') == 413


def test_real_extra_column_is_rejected_even_when_dimension_is_too_small():
    def inject(xml):
        cell = '<c r="J2" t="inlineStr"><is><t>unexpected</t></is></c>'
        return xml.replace('<sheetData>', '<dimension ref="A1:I2"/><sheetData>').replace('</row></sheetData>', cell+'</row></sheetData>')
    with pytest.raises(ValueError, match='最多九列'):
        parse_daily_workbook(modify_sheet(xlsx_bytes(), inject))


@pytest.mark.asyncio
async def test_rejected_chunked_upload_closes_already_opened_spool_files(monkeypatch):
    from fastapi import FastAPI
    from starlette import formparsers

    from app import yingyongbao_api
    original = formparsers.SpooledTemporaryFile
    opened = []
    def track(*args, **kwargs):
        spool = original(*args, **kwargs)
        opened.append(spool)
        return spool
    monkeypatch.setattr(formparsers, 'SpooledTemporaryFile', track)
    monkeypatch.setattr(yingyongbao_api, 'MAX_MULTIPART_BYTES', 256)
    app = FastAPI()
    app.include_router(yingyongbao_api.router)
    chunks = iter([
        b'--audit\r\nContent-Disposition: form-data; name="file"; filename="a.xlsx"\r\nContent-Type: application/octet-stream\r\n\r\n'+b'a'*16,
        b'b'*300,
    ])
    messages = []
    async def receive():
        return {'type':'http.request','body':next(chunks),'more_body':True}
    async def send(message):
        messages.append(message)
    scope = {'type':'http','method':'POST','path':'/api/v1/yingyongbao/imports',
        'raw_path':b'/api/v1/yingyongbao/imports','query_string':b'', 'root_path':'',
        'scheme':'http','http_version':'1.1','client':('127.0.0.1',1),'server':('test',80),
        'headers':[(b'content-type',b'multipart/form-data; boundary=audit')]}
    try:
        await app(scope, receive, send)
        assert next(m['status'] for m in messages if m['type']=='http.response.start') == 413
        assert opened and all(spool.closed for spool in opened)
    finally:
        for spool in opened:
            spool.close()


@pytest.mark.asyncio
async def test_import_lock_must_refresh_a_preloaded_identity_map(db_session):
    await seed(db_session)
    await import_daily_workbook(db_session, workbook([record()]), 'first.xlsx')
    await db_session.commit()
    cached = await db_session.scalar(select(StoreListing))
    assert cached.version_claimed == '2.0'
    maker = async_sessionmaker(db_session.bind, expire_on_commit=False)
    async with maker() as writer:
        await writer.execute(update(StoreListing).where(StoreListing.id == cached.id).values(
            version_claimed='9.0', detail_verified_at=DAY+timedelta(days=2)))
        await writer.commit()
    await import_daily_workbook(db_session,
        workbook([record(version='3.0')], DAY+timedelta(days=1)), 'second.xlsx')
    await db_session.commit()
    await db_session.refresh(cached)
    assert cached.version_claimed == '9.0'


def test_fresh_install_can_rollback_and_reupgrade_daily_migration(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv('DATABASE_URL', f'sqlite+aiosqlite:///{(tmp_path / "roundtrip.sqlite").as_posix()}')
    get_settings.cache_clear()
    cfg = Config(str(root / 'alembic.ini'))
    cfg.set_main_option('script_location', str(root / 'alembic'))
    cfg.attributes['configure_logger'] = False
    try:
        command.upgrade(cfg, 'head')
        command.downgrade(cfg, '20261028_0024')
        command.upgrade(cfg, 'head')
    finally:
        get_settings.cache_clear()
