"""Regression tests for serving the application under a URL prefix."""
import httpx
import pytest
from fastapi import FastAPI

from app.config import Settings
from app.main import app as application


@pytest.mark.asyncio
@pytest.mark.filterwarnings("error:Duplicate Operation ID:UserWarning")
async def test_prefixed_page_docs_and_open_api():
    # Regenerate the schema even if another test already populated the cache.
    application.openapi_schema = None
    parent = FastAPI()
    parent.mount('/soft', application)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=parent), base_url='http://testserver') as client:
        login = await client.get('/soft/login')
        assert login.status_code == 200
        assert 'content="/soft"' in login.text
        assert 'src="/soft/static/login.js"' in login.text
        assert (await client.get('/soft/static/login.js')).status_code == 200
        # Uptime probes use HEAD; page entry routes must not 405 on it.
        # Anonymous semantics mirror GET: prefix hop 307, dashboard 302 to
        # login, login page itself 200.
        assert (await client.head('/soft')).status_code == 307
        assert (await client.head('/soft/')).status_code == 302
        assert (await client.head('/soft/login')).status_code == 200
        docs = await client.get('/soft/docs')
        assert docs.status_code == 200
        assert len(docs.headers.get_list('content-security-policy')) == 1
        assert 'data-openapi-url="/soft/openapi.json"' in docs.text
        assert 'href="/soft/static/vendor/swagger-ui/swagger-ui.css"' in docs.text
        schema = await client.get('/soft/openapi.json', headers={'accept-encoding': 'gzip'})
        assert schema.status_code == 200
        assert schema.headers.get('content-encoding') == 'gzip'
        assert len(schema.headers.get_list('content-security-policy')) == 1
        assert {'url': '/soft'} in schema.json()['servers']
        assert '/api/v1/open/yingyongbao' in schema.json()['paths']
        assert (await client.get('/soft/api/openapi.json')).status_code == 200
        assert (await client.get('/soft/api/v1/ping')).status_code == 200
        assert (await client.get('/api/v1/ping')).status_code == 404


def test_prefix_configuration_validation():
    assert Settings(app_root_path='/soft/').app_root_path == '/soft'
    assert Settings(app_root_path='').app_root_path == ''
    with pytest.raises(ValueError):
        Settings(app_root_path='soft')
    with pytest.raises(ValueError):
        Settings(app_root_path='/soft/../other')
