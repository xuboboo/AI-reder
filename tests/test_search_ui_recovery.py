"""Version-search recovery exercised in an isolated browser with mocked API.

Requires Playwright and its Chromium runtime; no live application data is used.
"""
from pathlib import Path
import re

import pytest

playwright = pytest.importorskip('playwright.sync_api')


def test_search_recovers_after_reload_and_ignores_stale_results():
    html = Path('app/templates/index.html').read_text(encoding='utf-8')
    html = re.sub(r'<script\b[^>]*>.*?</script>', '', html, flags=re.S | re.I)
    html = html.replace('</head>', '<style>' + Path('app/static/styles.css').read_text(encoding='utf-8') + '</style></head>')
    script = Path('app/static/app.js').read_text(encoding='utf-8').replace('\ninit();', '\n/* isolated UI test */', 1)
    with playwright.sync_playwright() as p:
        if not Path(p.chromium.executable_path).exists():
            pytest.skip('Playwright Chromium runtime is not installed')
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.route('**/*', lambda route: route.fulfill(status=200, body=html, content_type='text/html'))

            def install():
                page.add_script_tag(content=script)
                page.evaluate('''() => {
                    state.me={user:{id:'owner',role:'owner'},workspace:{id:'workspace'}}; state.page='search';
                    document.querySelectorAll('.page').forEach(el=>el.classList.toggle('is-active',el.dataset.pagePanel==='search'));
                    toast=()=>{};
                    api=async path=>{
                        if(path==='/search/resolve') return {id:'search-1'};
                        if(path==='/search/requests/search-1') return {status:'succeeded',result:{selected_version:'1.2.3',confidence:0.9,evidence:[],catalog_matches:[]}};
                        throw Error('unexpected '+path);
                    };
                    wireEvents(); applyRoleVisibility();
                }''')

            page.goto('http://test.local/', wait_until='domcontentloaded')
            install()
            page.locator('#version-search-form [name="query"]').fill('Example App')
            page.locator('#version-search-form [name="official_url"]').fill('https://example.com/update')
            page.locator('#version-search-form [name="source_type"]').select_option('json')
            page.locator('#version-search-form [name="version_path"]').fill('latest.version')
            page.locator('#run-version-search').click()
            page.wait_for_function("document.querySelector('#version-search-result').textContent.includes('1.2.3')")
            page.reload(wait_until='domcontentloaded')
            install()
            page.evaluate('loadVersionSearch()')
            page.wait_for_function("document.querySelector('#version-search-result').textContent.includes('1.2.3')")
            assert page.locator('#version-search-form [name="query"]').input_value() == 'Example App'
            assert page.locator('#version-search-form [name="version_path"]').input_value() == 'latest.version'
            page.locator('#add-search-result').click()
            assert page.locator('#library-item-form [name="version_path"]').input_value() == 'latest.version'
            page.locator('#library-item-modal').evaluate('(element)=>element.close()')
            page.evaluate('''() => {
                api=async path=>{
                    if(path.endsWith('/old')) return await new Promise(resolve=>window.resolveOld=resolve);
                    return {status:'succeeded',result:{selected_version:'2.0',confidence:1,evidence:[],catalog_matches:[]}};
                };
                storeSearch('old',{query:'Old',source_config:{}}); void loadVersionSearch();
            }''')
            page.wait_for_function('typeof window.resolveOld === "function"')
            page.evaluate('''() => {
                storeSearch('new',{query:'New',source_config:{}}); void loadVersionSearch();
                resolveOld({status:'succeeded',result:{selected_version:'stale',confidence:1}});
            }''')
            page.wait_for_function("document.querySelector('#version-search-result').textContent.includes('2.0')")
            assert 'stale' not in page.locator('#version-search-result').inner_text()
            assert not errors
        finally:
            browser.close()
