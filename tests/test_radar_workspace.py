"""Offline browser regression for the radar workspace and its responsive controls."""
from pathlib import Path
import re

from playwright.sync_api import sync_playwright


def test_workspace_controls_and_responsive_records():
    root = Path(__file__).resolve().parents[1] / 'app'
    html = (root / 'templates/index.html').read_text(encoding='utf-8')
    html = re.sub(r'<script\b[^>]*>.*?</script>|<link\b[^>]*>', '', html, flags=re.S)
    script = (root / 'static/app.js').read_text(encoding='utf-8').replace('\ninit();', '\n', 1)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport={'width': 1440, 'height': 960})
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.route('**/*', lambda route: route.fulfill(body=html, content_type='text/html'))
            page.goto('http://test.local/')
            page.add_style_tag(path=str(root / 'static/styles.css'))
            page.add_script_tag(content=script)
            page.evaluate("""() => {
                state.me = {user:{role:'viewer'}, workspace:{id:'example'}};
                wireEvents();
                applyRoleVisibility();
                renderDonut([{source:'tencent', count:15}, {source:'lenovo', count:5}]);
                renderOverviewSources([{source:'tencent',health_score:90}],{sources:{tencent:{}}});
            }""")
            assert page.locator('#source-donut svg').bounding_box()['height'] > 85
            assert page.locator('#source-donut path').count() == 4
            assert page.locator('#overview-sources .score-line').count() == 0
            assert not page.locator('#quick-crawl').is_visible()
            assert not page.locator('.nav-item[data-page=team]').is_visible()
            page.evaluate("""() => {
                api = async path => path === '/tasks/summary' ? {active:0} : [];
                setPage('tasks');
            }""")
            page.click('.page.is-active .filter-tabs button[value=failed]')
            assert page.input_value('#tasks-status') == 'failed'
            page.evaluate("""async () => {
                let release;
                const slow = new Promise(resolve => {release = resolve});
                api = path => path === '/tasks/summary' ? {active:0} :
                    path.includes('status=failed') ? slow : [{id:'current',status:'running',task_type:'monitor.check'}];
                const first = loadTasks();
                document.querySelector('#tasks-status').value = 'running';
                await loadTasks();
                release([{id:'stale',status:'failed',task_type:'monitor.check'}]);
                await first;
            }""")
            assert 'current' in page.inner_text('#tasks-table')
            # A desktop-to-mobile resize must drop the sidebar offset on the first frame.
            assert page.locator('.main-column').evaluate("el => getComputedStyle(el).marginLeft") == '268px'
            page.set_viewport_size({'width': 390, 'height': 844})
            assert page.locator('.main-column').evaluate("el => getComputedStyle(el).marginLeft") == '0px'
            page.emulate_media(reduced_motion='reduce')
            page.wait_for_function("document.querySelector('#sidebar').inert")
            page.click('#mobile-menu')
            assert page.evaluate("document.activeElement.dataset.page") == 'tasks'
            page.keyboard.press('Tab')
            assert not page.evaluate("document.activeElement.closest('.main-column') !== null")
            page.keyboard.press('Escape')
            assert page.evaluate("document.activeElement.id") == 'mobile-menu'
            page.evaluate("history.replaceState(null, '', '?page=events&review=old&keep=1')")
            page.click('#mobile-menu')
            page.click('.nav-item[data-page=tasks]')
            assert page.url.endswith('?keep=1#tasks')
            assert page.get_attribute('#mobile-menu', 'aria-expanded') == 'false'
            assert not page.evaluate("document.querySelector('.main-column').inert")
            assert page.is_visible('#tasks-status')
            assert not page.is_visible('.page.is-active .filter-tabs')
            assert page.locator('#tasks-table tr').evaluate("el => getComputedStyle(el).display") == 'grid'
            assert page.locator('#tasks-table td').nth(1).get_attribute('data-label') == '状态'
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            page.set_viewport_size({'width': 320, 'height': 844})
            page.evaluate("""() => {
                document.querySelector('#tasks-table').innerHTML =
                    '<tr><td class="empty-state" colspan="8">暂无任务</td></tr>';
            }""")
            wrap = page.locator('.page.is-active .table-wrap').first
            assert wrap.evaluate('el => el.scrollWidth === el.clientWidth')
            assert page.get_by_text('暂无任务', exact=True).first.is_visible()
            # Busy toolbar actions must retain their footprint and a visible
            # indicator even when the mobile layout hides the text label.
            page.evaluate("state.me.user.role='owner'; applyRoleVisibility()")
            for width in (1440, 390):
                page.set_viewport_size({'width': width, 'height': 844})
                for selector in ('#quick-crawl', '#refresh-current'):
                    control = page.locator(selector)
                    if selector == '#refresh-current' and width == 390:
                        assert not control.is_visible()
                        continue
                    before = control.bounding_box()
                    control.evaluate('el => setLoading(el, true)')
                    assert control.is_disabled()
                    assert control.get_attribute('aria-busy') == 'true'
                    assert control.bounding_box()['width'] == before['width']
                    assert control.evaluate("el => getComputedStyle(el,'::before').width") == '14px'
                    control.evaluate('el => setLoading(el, false)')
                    assert control.is_enabled() and control.locator('svg').is_visible()
            page.evaluate("state.me.user.role='viewer'; applyRoleVisibility(); loadPage = async () => {}; setPage('team')")
            assert page.url.endswith('#overview')
            assert page.is_visible('[data-page-panel=overview]')
            assert not errors
        finally:
            browser.close()

def test_login_spinner_and_retry():
    root = Path(__file__).resolve().parents[1] / 'app'
    html = (root / 'templates/login.html').read_text(encoding='utf-8')
    html = re.sub(r'<script\b[^>]*>.*?</script>|<link\b[^>]*>', '', html, flags=re.S)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport={'width': 320, 'height': 700})
            page.set_content(html)
            page.add_style_tag(path=str(root / 'static/styles.css'))
            page.evaluate("""() => {
                window.fetch = () => new Promise(resolve => {
                    window.failLogin = () => resolve({ok:false, json:async()=>({detail:'Invalid login'})});
                });
            }""")
            page.add_script_tag(path=str(root / 'static/login.js'))
            page.fill('#login-email', 'test@example.org')
            page.fill('#login-password', 'ExamplePassword')
            page.click('#toggle-password')
            assert page.get_attribute('#login-password', 'type') == 'text'
            page.click('#toggle-password')
            page.press('#login-password', 'Enter')
            button = page.locator('.login-submit')
            assert button.is_disabled()
            assert button.evaluate("el => el.getAnimations({subtree:true}).filter(a => a.animationName === 'spin').length") == 1
            page.evaluate('window.failLogin()')
            assert page.inner_text('#login-error') == 'Invalid login'
            footer = page.locator('.login-footer')
            assert footer.is_visible()
            assert footer.locator('a').get_attribute('href') == 'https://www.onlinedown.net/'
            assert footer.bounding_box()['y'] > button.bounding_box()['y'] + button.bounding_box()['height']
            assert button.is_enabled() and button.locator('svg').is_visible()
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
        finally:
            browser.close()


def test_login_radar_motion_and_reduced_motion():
    root = Path(__file__).resolve().parents[1] / 'app'
    html = (root / 'templates/login.html').read_text(encoding='utf-8')
    html = re.sub(r'<link\b[^>]*>|<script\b[^>]*>.*?</script>', '', html, flags=re.S)
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            page = browser.new_page(viewport={'width': 1440, 'height': 960}, reduced_motion='no-preference')
            page.set_content(html)
            page.add_style_tag(path=str(root / 'static/styles.css'))
            assert page.locator('.radar-orbit-ring').evaluate("el => getComputedStyle(el).animationName") == 'radar-orbit'
            assert page.locator('.radar-hub-glow').evaluate("el => getComputedStyle(el).animationName") == 'radar-hub'
            assert page.locator('.radar-ripple-1').evaluate("el => getComputedStyle(el).animationName") == 'radar-ripple'
            assert page.locator('.radar-blip-1').evaluate("el => getComputedStyle(el).animationName") == 'radar-blip'
            assert page.locator('.radar-app-chrome').evaluate("el => getComputedStyle(el).animationName") == 'radar-float'
            orbit1 = page.locator('.radar-orbit-ring').evaluate("el => getComputedStyle(el).transform")
            float1 = page.locator('.radar-app-chrome').evaluate("el => getComputedStyle(el).transform")
            page.wait_for_timeout(900)
            orbit2 = page.locator('.radar-orbit-ring').evaluate("el => getComputedStyle(el).transform")
            float2 = page.locator('.radar-app-chrome').evaluate("el => getComputedStyle(el).transform")
            assert orbit1 != orbit2, 'radar scan ring should orbit over time'
            assert float1 != float2, 'app tiles should float over time'
            # Reduced motion stops every radar animation and leaves the original static illustration.
            page.emulate_media(reduced_motion='reduce')
            for selector in ('.radar-orbit-ring', '.radar-hub-glow', '.radar-ripple-1', '.radar-blip-1', '.radar-app-chrome'):
                assert page.locator(selector).evaluate("el => getComputedStyle(el).animationName") == 'none', selector
            assert page.locator('.radar-ripple-1').evaluate("el => getComputedStyle(el).opacity") == '0'
            assert page.locator('.radar-hub-glow').evaluate("el => getComputedStyle(el).opacity") == '0.09'
            assert not page.evaluate("document.documentElement.scrollWidth > innerWidth")
        finally:
            browser.close()


def test_brand_footer_rolls_over_at_beijing_midnight():
    from datetime import datetime, timezone

    root = Path(__file__).resolve().parents[1] / 'app'
    script = (root / 'static/theme-init.js').read_text(encoding='utf-8')
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            for template in ('login', 'index'):
                html = (root / f'templates/{template}.html').read_text(encoding='utf-8')
                assert 'huajun.png' in html and 'huajun.ico' in html
                footer = re.search(r'<footer\b.*?</footer>', html, re.S).group()
                page = browser.new_page(timezone_id='America/Los_Angeles')
                page.clock.install(time=datetime(2026, 12, 31, 15, 59, 50, tzinfo=timezone.utc))
                page.set_content(f'<script>{script}</script>{footer}')
                assert page.inner_text('[data-copyright-year]') == '2026'
                page.clock.fast_forward(11000)
                assert page.inner_text('[data-copyright-year]') == '2027'
                page.close()
        finally:
            browser.close()
