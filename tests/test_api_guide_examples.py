"""The downloadable integration script must keep events and checkpoints together."""
import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

ROOT=Path(__file__).resolve().parents[1]

def load(path,name):
    spec=importlib.util.spec_from_file_location(name,ROOT/path)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_example_restart_and_filter_identity(tmp_path):
    m=load('app/static/api-examples/radar_sync.py','radar_sync_example')
    state=tmp_path/'sync.sqlite3'
    def fetch(base,key,path,params):
        assert params['cursor'] in ('start','first','second')
        if params['cursor']=='start':
            return {'items':[{'id':'event-1'}],'resume_cursor':'first','latest_cursor':'future','has_more':True}
        if params['cursor']=='first':
            return {'items':[{'id':'event-2'}],'resume_cursor':'second','latest_cursor':'future','has_more':False}
        return {'items':[],'resume_cursor':'second','has_more':False}
    params={'event_types':['store_first_seen','store_version_changed'],'source':'tencent'}
    first=m.sync_events('http://localhost','secret','events',params,state,fetch=fetch)
    assert first['inserted']==2 and first['pages']==2 and first['cursor']=='second'
    second=m.sync_events('http://localhost','secret','events',params,state,fetch=fetch)
    assert second['inserted']==0 and second['cursor']=='second'
    replay=m.sync_events('http://localhost','secret','events',params,state,reset=True,fetch=fetch)
    assert replay['received']==2 and replay['inserted']==0
    other=m.sync_events('http://localhost','secret','events',{**params,'source':'lenovo'},state,fetch=fetch)
    assert other['stream']!=first['stream'] and other['inserted']==2
    other_key=m.sync_events('http://localhost','other-key','events',params,state,fetch=fetch)
    assert other_key['stream']!=first['stream'] and other_key['inserted']==2
    with sqlite3.connect(state) as db:
        assert 'secret' not in json.dumps(db.execute('SELECT * FROM checkpoints').fetchall())


def test_example_page_failure_does_not_advance_checkpoint(tmp_path):
    m=load('app/static/api-examples/radar_sync.py','radar_sync_atomic')
    state=tmp_path/'sync.sqlite3'
    def fail_mid_page(*args):
        return {'items':[{'id':'good'},{'broken':'missing-id'}],'resume_cursor':'ahead','has_more':False}
    with pytest.raises(KeyError):
        m.sync_events('http://localhost','secret','events',{},state,fetch=fail_mid_page)
    with sqlite3.connect(state) as db:
        assert db.execute('SELECT COUNT(*) FROM checkpoints').fetchone()[0]==0
        assert db.execute('SELECT COUNT(*) FROM events').fetchone()[0]==0


def test_published_guide_matches_canonical_source():
    build=load('scripts/build-api-guide.py','build_api_guide')
    assert (ROOT/'app/static/api-guide.html').read_text(encoding='utf-8')==build.render()
    assert (ROOT/'app/static/api-guide.md').read_bytes()==(ROOT/'docs/OPEN_API_GUIDE.md').read_bytes()
    assert (ROOT/'app/static/yingyongbao-api.md').read_bytes()==(ROOT/'docs/YINGYONGBAO_API_CLIENT.md').read_bytes()
