const brandTitle = document.title;
const APP_ROOT = document.querySelector('meta[name=app-root]')?.content || '';
const appUrl = path => APP_ROOT + path;
const SOURCE_NAMES = {yingyongbao: '应用宝（手动导入）',tencent: '腾讯软件中心', qihoo360: '360 软件开放平台', lenovo: '联想应用商店', custom_library:'自定义监控库', catalog:'软件目录', github_release:'GitHub Releases', winget:'WinGet', official_json:'官方 JSON', official_appcast:'官方 Appcast'};
const SOURCE_SHORT = {yingyongbao: '应用宝',tencent: '腾讯', qihoo360: '360', lenovo: '联想'};
const EVENT_NAMES = {store_first_seen: '新软件', store_version_changed: '版本更新', store_metadata_changed: '信息变化', store_disappeared: '疑似下架', library_version_changed:'监控库更新', library_check_failed:'监控失败', library_check_recovered:'监控恢复', source_degraded:'来源降级', source_cooldown:'来源冷却', source_half_open:'恢复探测', source_blocked:'来源阻断', source_recovered:'来源恢复', source_disabled:'来源停用', source_maintenance:'来源维护', review_pending:'等待复核', heat_auth_expired:'登录态失效'};
const EVENT_CLASS = {store_first_seen: 'new', store_version_changed: 'update', store_metadata_changed: 'meta', store_disappeared: 'dead', library_version_changed:'update', library_check_failed:'dead', library_check_recovered:'new', source_degraded:'meta', source_cooldown:'meta', source_half_open:'meta', source_blocked:'dead', source_recovered:'new', source_disabled:'dead', source_maintenance:'meta', heat_auth_expired:'dead'};
const ROLE_NAMES = {owner: '所有者', admin: '管理员', viewer: '只读'};
const CHANNEL_NAMES = {feishu: '飞书机器人', telegram: 'Telegram Bot', ntfy: 'ntfy', webhook: '通用 Webhook'};
const STATUS_NAMES = {pending: '待发送', sending: '发送中', retry: '等待重试', sent: '已发送', dead: '失败', queued:'排队', dispatched:'已分发', running: '运行中', succeeded: '成功', success: '成功', failed: '失败', skipped: '已跳过', active:'正常', inactive:'已停用', paused:'暂停', resolving:'检查中', error:'异常', canceled:'已取消', processing:'处理中', partial:'部分成功', unknown:'待检测', healthy:'健康', degraded:'降级', cooldown:'冷却中', half_open:'半开探测', blocked:'已阻断', disabled:'已停用', maintenance:'维护中', network:'网络检测', business:'业务检测', collection:'真实采集', manual:'手动检测', approved:'已通过', rejected:'已拒绝', ignored:'已忽略', expired:'已过期', verified:'已验证', downloading:'下载中', skipped:'已跳过', low:'低风险', medium:'中风险', high:'高风险', critical:'严重风险', unsupported_platform:'非 Windows 节点', valid:'签名有效', notsigned:'未签名', hashmismatch:'哈希不匹配'};

const state = {
  page: 'overview', me: null, csrf: '', stats: null, config: null,
  events: [], listings: [], sources: [], runs: [], notifications: [], channels: [], rules: [], team: [], apiKeys: [], audits: [],
  historyOffsets: {notifications:0,email:0,imports:0,review:0,artifact:0},
  library: [], libraryStats: null, libraryOffset: 0, libraryLimit: 50, libraryHasMore: false, imports: [], tasks: [], activeSearch: null,
  apiKeyUsage: [], apiLogs: null, apiLogsOffset: 0, apiLogsLimit: 50,
  twEntries: [], twUnmatched: [], twPage: null, twUpdates: null, twOffset: 0, twUpdatesOffset: 0, twLoadSequence: 0,
  sourceSummaries: {}, sourceHealthSamples: [], sourceHealthEvents: [], selectedHealthSource: 'tencent',
  runtimeSummary: null, runtimeTimeline: null, monitoringTimer: null,
  qualitySummary: null, reviews: [], artifacts: [], activeReview: null,
  heat: null, heatSettings: null, emailReportFormDirty: false
};

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const escapeHtml = value => String(value ?? '').replace(/[&<>'"]/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[char]));
const safeExternalUrl = value => {
  const url = String(value || '').trim();
  if (!url) return '';
  if (url.startsWith('//')) return 'https:' + url; // 协议相对 URL 固定为 https
  if (/^https?:\/\//i.test(url)) return url;
  return ''; // javascript:、data:、vbscript: 等一律拒绝
};
const safeHostname = value => { try { return new URL(value).hostname; } catch { return ''; } };
const safeFilename = value => { try { return new URL(value).pathname.split('/').pop() || ''; } catch { return ''; } };
const initials = value => (String(value || 'R').trim().match(/[\p{L}\p{N}]/u)?.[0] || 'R').toUpperCase();
const compactNumber = value => new Intl.NumberFormat('zh-CN', {notation: Number(value) >= 10000 ? 'compact' : 'standard', maximumFractionDigits: 1}).format(Number(value || 0));
/** Human-readable milliseconds: <1s as ms, <90s in seconds, then minutes/hours. */
const formatLatency = value => {
  const n = Number(value);
  if (!Number.isFinite(n) || n <= 0) return '—';
  if (n < 1000) return `${Math.round(n)}ms`;
  const s = n / 1000;
  if (s < 90) return `${s.toFixed(s < 10 ? 1 : 0)} 秒`;
  const m = s / 60;
  if (m < 90) return `${m.toFixed(m < 10 ? 1 : 0)} 分钟`;
  return `${(m / 60).toFixed(1)} 小时`;
};
/** Fixed-integer milliseconds for footers that must stay in ms (no unit switching). */
const formatMs = value => (value == null || !Number.isFinite(Number(value))) ? '—' : `${Math.round(Number(value))}ms`;
/** Server stores UTC. Bare ISO without Z is still treated as UTC to avoid +8h display skew on Chinese Windows. */
const parseInstant = value => {
  if (value == null || value === '') return null;
  if (value instanceof Date) return Number.isNaN(value.getTime()) ? null : value;
  if (typeof value === 'number') {
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? null : date;
  }
  let text = String(value).trim();
  if (!text) return null;
  // Pure YYYY-MM-DD is midnight-local in some engines; pin to UTC midnight so
  // day-boundary data never shifts into the next day on Chinese Windows.
  if (/^\d{4}-\d{2}-\d{2}$/.test(text)) text += 'T00:00:00Z';
  const normalized = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(text)
    ? text
    : /T\d{2}:\d{2}/.test(text)
      ? `${text}Z`
      : text;
  const date = new Date(normalized);
  return Number.isNaN(date.getTime()) ? null : date;
};
const formatDate = (value, withTime = true) => {
  const date = parseInstant(value);
  if (!date) return '—';
  return new Intl.DateTimeFormat('zh-CN', withTime
    ? { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false }
    : { year: 'numeric', month: 'short', day: 'numeric' }
  ).format(date);
};
const relativeTime = value => {
  const date = parseInstant(value);
  if (!date) return '从未';
  const seconds = Math.round((date.getTime() - Date.now()) / 1000);
  const ranges = [[31536000,'year'],[2592000,'month'],[604800,'week'],[86400,'day'],[3600,'hour'],[60,'minute']];
  const rtf = new Intl.RelativeTimeFormat('zh-CN', {numeric:'auto'});
  for (const [amount, unit] of ranges) if (Math.abs(seconds) >= amount) return rtf.format(Math.round(seconds / amount), unit);
  return rtf.format(seconds, 'second');
};
const duration = (start, end) => {
  const a = parseInstant(start);
  const b = parseInstant(end);
  if (!a || !b) return '—';
  const s = Math.max(0, (b.getTime() - a.getTime()) / 1000);
  return s < 60 ? `${s.toFixed(1)} 秒` : `${Math.floor(s/60)}分 ${Math.round(s%60)}秒`;
};
const cookie = name => document.cookie.split('; ').find(row => row.startsWith(`${name}=`))?.split('=').slice(1).join('=') || '';

/**
 * Modal forms use method="dialog". Cancel/× are type=button + data-close-dialog.
 * Legacy value=cancel submitters are still skipped so preventDefault cannot trap them.
 */
function isCancelDialogSubmit(event) {
  const submitter = event?.submitter;
  if (!submitter) return false;
  return String(submitter.value || '') === 'cancel';
}

function closeOpenDialogs() {
  $$('dialog[open]').forEach(dialog => {
    try { dialog.close('cancel'); } catch { /* ignore */ }
  });
}


/** In-app confirm replaces window.confirm for destructive actions. */
function confirmDialog({ title = '确认操作', message = '', confirmText = '确认', danger = true } = {}) {
  return new Promise(resolve => {
    // If a confirm dialog is already open, refuse the new request so two
    // promises never hang simultaneously (caller resolves false immediately).
    if (document.querySelector('#confirm-modal')?.open) { resolve(false); return; }
    const dialog = $('#confirm-modal');
    const form = $('#confirm-form');
    if (!dialog || !form || typeof dialog.showModal !== 'function') {
      resolve(window.confirm(message || title));
      return;
    }
    $('#confirm-title').textContent = title;
    $('#confirm-message').textContent = message;
    const accept = $('#confirm-accept');
    accept.textContent = confirmText;
    accept.className = danger ? 'button danger' : 'button primary';
    accept.value = 'confirm';
    let settled = false;
    const finish = (ok) => {
      if (settled) return;
      settled = true;
      form.removeEventListener('submit', onSubmit);
      resolve(Boolean(ok));
    };
    const onSubmit = (event) => {
      // Cancel is type=button; only the danger/primary accept submits.
      if (isCancelDialogSubmit(event)) return;
      // method=dialog closes natively; settle from submitter value.
      const ok = String(event.submitter?.value || '') === 'confirm';
      finish(ok);
    };
    form.addEventListener('submit', onSubmit);
    dialog.addEventListener('close', () => finish(dialog.returnValue === 'confirm'), { once: true });
    try {
      if (dialog.open) dialog.close('cancel');
      dialog.returnValue = '';
      dialog.showModal();
    } catch {
      finish(window.confirm(message || title));
    }
  });
}

async function handleDelegatedAction(event) {
  const btn = event.target.closest('[data-action]');
  if (!btn || btn.disabled) return;
  // Ignore pure navigation / form controls
  const action = btn.dataset.action;
  if (!action) return;
  const id = btn.dataset.id;
  const source = btn.dataset.source;
  event.preventDefault();
  event.stopPropagation();
  try {
    if (action === 'test-channel') return void testChannel(id, btn);
    if (action === 'edit-channel') return void openChannelModal(state.channels.find(channel => channel.id === id));
    if (action === 'edit-team-user') return void openUserModal(state.team.find(member => member.id === id));
    if (action === 'delete-team-user') return void deleteTeamUser(id);
    if (action === 'delete-audit-log') return void deleteAuditLog(id);
    if (action === 'delete-channel') return void deleteChannel(id);
    if (action === 'edit-rule') return void openRuleModal(state.rules.find(r => r.id === id));
    if (action === 'delete-rule') return void deleteRule(id);
    if (action === 'history-page') {
      const key = btn.dataset.history; state.historyOffsets[key] = Math.max(0, state.historyOffsets[key] + Number(btn.dataset.step));
      if (key==='notifications') return void loadNotificationsPage();
      if (key==='email') return void loadEmailReport();
      if (key==='imports') return void loadImports();
      return void loadQuality();
    }
    if (['history-notification','history-import','history-email','history-review','history-artifact'].includes(action)) {
      const resource = { 'history-notification':'notifications', 'history-import':'library/imports', 'history-email':'email-report/logs', 'history-review':'quality/reviews', 'history-artifact':'quality/artifacts' }[action];
      const restore = btn.dataset.hidden === 'true';
      if (!restore) {
        const ok = await confirmDialog({title:'隐藏记录',message:'记录将从当前列表隐藏；业务数据、统计、去重信息和相关文件会保留。可在“查看已隐藏”中恢复。',confirmText:'隐藏',danger:true});
        if (!ok) return;
      }
      await api(`/${resource}/${encodeURIComponent(id)}/${restore?'restore':'hide'}`,{method:'POST'});
      toast(restore?'记录已恢复':'记录已隐藏','','success');
      if (action==='history-import') return void loadImports();
      if (action==='history-email') return void loadEmailReport();
      if (action==='history-review'||action==='history-artifact') return void loadQuality();
      return void loadNotificationsPage();
    }
    if (action === 'retry-notification') {
      await api(`/notifications/${id}/retry`, { method: 'POST' });
      toast('已重新入队', '', 'success');
      return void loadNotificationsPage();
    }
    if (action === 'revoke-key') return void revokeApiKey(id);
    if (action === 'edit-api-key') return void openApiKeyEditor(id);
    if (action === 'rotate-api-key') return void rotateApiKey(id);
    if (action === 'enable-key') return void enableApiKey(id);
    if (action === 'logs-for-key') return void filterLogsForKey(id);
    if (action === 'tw-delete') return void deleteTargetedEntry(id);
    if (action === 'library-check') return void checkLibraryItem(id, btn);
    if (action === 'library-edit') return void openLibraryModal(state.library.find(x => x.id === id));
    if (action === 'library-delete') return void deleteLibraryItem(id);
    if (action === 'delete-task') {
      const ok = await confirmDialog({title:'隐藏任务记录',message:'将这条已结束的任务从列表中隐藏；关联记录和去重信息保留，历史记录按系统保留策略清理。',confirmText:'隐藏记录',danger:true});
      if (!ok) return;
      await api(`/tasks/${encodeURIComponent(id)}/hide`, {method:'POST'});
      toast('任务记录已隐藏', '', 'success');
      return void loadTasks();
    }
    if (action === 'restore-task') {
      await api(`/tasks/${encodeURIComponent(id)}/restore`, {method:'POST'});
      toast('任务记录已恢复', '', 'success');
      return void loadTasks();
    }
    if (action === 'retry-task') {
      await api(`/tasks/${id}/retry`, { method: 'POST' });
      toast('任务已重新排队', '', 'success');
      return void loadTasks();
    }
    if (action === 'cancel-task') {
      const ok = await confirmDialog({
        title: '取消任务',
        message: '确定取消该排队/重试中的任务？已开始执行的任务可能仍会跑完当前尝试。',
        confirmText: '取消任务',
        danger: true,
      });
      if (!ok) return;
      await api(`/tasks/${id}/cancel`, { method: 'POST' });
      toast('任务已取消', '', 'success');
      return void loadTasks();
    }
    if (action === 'retry-artifact') {
      await api(`/quality/artifacts/${id}/retry`, { method: 'POST' });
      toast('验证任务已重新排队', '', 'success');
      return void loadQuality();
    }
    if (action === 'crawl-source') return void crawlSource(source, btn);
    if (action === 'probe-source') return void probeSource(source, btn);
    if (action === 'half-open-source') return void halfOpenSource(source, btn);
    if (action === 'configure-source') return void openSourceControl(source);
  } catch (error) {
    toast('操作失败', error.message, 'error');
  }
}


/** FastAPI detail may be string | object | validation array — never pass raw objects to Error/toast. */
function formatApiDetail(detail, fallback = '请求失败') {
  if (detail == null || detail === '') return fallback;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    const parts = detail.map(item => {
      if (typeof item === 'string') return item;
      if (item && typeof item === 'object') {
        const loc = Array.isArray(item.loc) ? item.loc.filter(x => x !== 'body' && x !== 'query').join('.') : '';
        const msg = item.msg || item.message || JSON.stringify(item);
        return loc ? `${loc}: ${msg}` : String(msg);
      }
      return String(item);
    }).filter(Boolean);
    return parts.join('；') || fallback;
  }
  if (typeof detail === 'object') {
    if (typeof detail.msg === 'string') return detail.msg;
    if (typeof detail.message === 'string') return detail.message;
    try { return JSON.stringify(detail); } catch { return fallback; }
  }
  return String(detail);
}

async function api(path, options = {}) {
  const method = (options.method || 'GET').toUpperCase();
  const headers = new Headers(options.headers || {});
  if (options.body && !(options.body instanceof FormData)) headers.set('Content-Type', 'application/json');
  if (!['GET','HEAD','OPTIONS'].includes(method)) headers.set('X-CSRF-Token', state.csrf || decodeURIComponent(cookie('radar_csrf')));
  const response = await fetch(appUrl(`/api/v1${path}`), {...options, method, headers});
  if (response.status === 401) { location.replace(appUrl('/login')); throw new Error('登录状态已失效'); }
  const type = response.headers.get('content-type') || '';
  const data = type.includes('application/json') ? await response.json().catch(() => ({})) : await response.text();
  if (!response.ok) {
    const message = typeof data === 'object' && data !== null
      ? formatApiDetail(data.detail ?? data, `请求失败 ${response.status}`)
      : (data || `请求失败 ${response.status}`);
    throw new Error(message);
  }
  return data;
}

function toast(title, message = '', type = 'info') {
  const el = document.createElement('div');
  el.className = `toast ${type}`;
  const safeMessage = message == null || message === '' ? '' : formatApiDetail(message, typeof message === 'string' ? message : '');
  el.innerHTML = `<span class="toast-icon">${type === 'success' ? '✓' : type === 'error' ? '!' : 'i'}</span><div><strong>${escapeHtml(title)}</strong><small>${escapeHtml(safeMessage)}</small></div><button aria-label="关闭">×</button>`;
  $('#toast-stack').append(el);
  const remove = () => el.remove();
  $('button', el).addEventListener('click', remove);
  setTimeout(remove, 5000);
}

function setLoading(button, loading = true) {
  if (!button) return;
  button.disabled = loading;
  if (button.id === 'quick-crawl' || button.id === 'refresh-current') {
    button.setAttribute('aria-busy', String(loading));
    return;
  }
  button.dataset.oldText ||= button.innerHTML;
  button.innerHTML = loading ? '<span>处理中…</span>' : button.dataset.oldText;
}

function softwareIcon(item) {
  // Store feeds occasionally use icon URLs with leading whitespace,
  // protocol-relative (//cdn.example/…) or plain http:// prefixes. Trim and
  // pin to https so the strict img-src CSP (self, data:, https:) never
  // blocks them.
  const icon = item.icon_url
    ? (item.icon_url.trim().replace(/^\/\//, 'https://').replace(/^http:\/\//i, 'https://') || null)
    : null;
  const image = icon ? `<img src="${escapeHtml(icon)}" alt="" loading="lazy" referrerpolicy="no-referrer">` : escapeHtml(initials(item.name));
  return `<span class="software-icon">${image}</span>`;
}
function sourceBadge(source) { return `<span class="badge source">${escapeHtml(SOURCE_NAMES[source] || source)}</span>`; }
function eventBadge(type) { return `<span class="badge ${EVENT_CLASS[type] || 'meta'}">${escapeHtml(EVENT_NAMES[type] || type)}</span>`; }
function statusBadge(status) { return `<span class="badge ${escapeHtml(status)}">${escapeHtml(STATUS_NAMES[status] || status)}</span>`; }

async function loadMe() {
  const data = await api('/auth/me');
  state.me = data;
  state.csrf = data.csrf_token;
  const {user, workspace} = data;
  $('#workspace-title').textContent = workspace.name;
  $('#user-name').textContent = user.display_name;
  $('#greeting-name').textContent = user.display_name;
  // 问候语按本机时段切换，避免凌晨还显示「早上好」。
  const greetingWord = $('#greeting-word');
  if (greetingWord) {
    const hour = new Date().getHours();
    greetingWord.textContent = hour < 5 ? '夜深了' : hour < 9 ? '早上好' : hour < 12 ? '上午好' : hour < 18 ? '下午好' : '晚上好';
  }
  $('#user-role').textContent = ROLE_NAMES[user.role] || user.role;
  $('#user-avatar').textContent = initials(user.display_name);
  $('.collection-monitor').title = `${workspace.name} · 查看数据源与采集状态`;
  const admin = ['owner','admin'].includes(user.role);
  $$('.admin-only').forEach(el => el.hidden = !admin);
  $$('.owner-only').forEach(el => el.hidden = user.role !== 'owner');
}

let themeMode = 'light';

/** 应用主题：'light' | 'system' | 'dark'；'system' 按 prefers-color-scheme 解析。 */
function applyThemeMode(mode) {
  const effective = mode === 'system' ? (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light') : mode;
  document.documentElement.dataset.theme = effective;
  const metaTheme = document.querySelector('#meta-theme-color');
  if (metaTheme) metaTheme.setAttribute('content', effective === 'dark' ? '#101010' : '#f5f5f5');
  $$('#theme-seg [data-theme-option]').forEach(button => button.classList.toggle('active', button.dataset.themeOption === mode));
  // ECharts 画布颜色不随 CSS 变量走，切换主题后用新调色板重绘当前数据
  if (state.page === 'overview') {
    if (window._lastTrendData) renderTrend(window._lastTrendData);
    if (window._lastDonutRows) renderDonut(window._lastDonutRows);
  }
  // 运行监控的自绘 SVG 折线/悬停点同样使用主题调色板，切换时立即重绘
  if (state.page === 'monitoring' && state.runtimeTimeline) renderRuntimeChart(state.runtimeTimeline.points || []);
}

function setPage(page, updateHash = true) {
  const target = $$('.nav-item[data-page]').find(item => item.dataset.page === page);
  if (!target || (target.classList.contains('admin-only') && !['owner','admin'].includes(state.me?.user?.role))) {
    page = 'overview';
    updateHash = true;
  }
  if (page !== 'monitoring' && state.monitoringTimer) { clearInterval(state.monitoringTimer); state.monitoringTimer = null; }
  state.page = page;
  if (page !== 'notifications') state.emailReportFormDirty = false; // 离开通知页后，下次进入重新同步服务端配置
  $$('.page').forEach(panel => panel.classList.toggle('is-active', panel.dataset.pagePanel === page));
  const panel = $('.page.is-active');
  if (panel && !panel.querySelector('.section-jumps')) {
    const headings = $$('h2', panel).filter(h => !h.closest('[hidden],details,.admin-only[hidden]'));
    if (headings.length >= 4 && page !== 'overview') {
      const nav = document.createElement('nav');
      nav.className = 'section-jumps';
      nav.setAttribute('aria-label', '本页分区');
      for (const heading of headings) {
        const jump = document.createElement('button');
        jump.type = 'button';
        jump.textContent = heading.textContent;
        jump.onclick = () => {
          heading.tabIndex = -1;
          heading.focus({preventScroll:true});
          heading.scrollIntoView({block:'start'});
        };
        nav.append(jump);
      }
      panel.querySelector('.page-heading')?.after(nav);
    }
  }
  const activeLink = $('.nav-item[data-page="' + page + '"]');
  $('#current-view').textContent = activeLink?.title || '总览';
  document.title = `${$('#current-view').textContent} · ${brandTitle}`;
  $$('.rail button').forEach(link => link.classList.toggle('selected', link.dataset.page === page));
  $$('.nav-item').forEach(item => {
    const current = item.dataset.page === page;
    item.classList.toggle('is-active', current);
    if (current) item.setAttribute('aria-current', 'page');
    else item.removeAttribute('aria-current');
  });

  closeMobileMenu();
  if (updateHash) {
    const url = new URL(location.href);
    url.searchParams.delete('page');
    url.searchParams.delete('review');
    url.hash = page;
    history.replaceState(null, '', url);
  }
  loadPage(page).catch(error => toast('加载失败', error.message, 'error'));
  window.scrollTo({top: 0, behavior: 'smooth'});
}

async function loadPage(page) {
  if (page === 'overview') return loadOverview();
  if (page === 'events') return loadEvents();
  if (page === 'catalog') return loadCatalog();
  if (page === 'library') return loadLibrary();
  if (page === 'search') return loadVersionSearch();
  if (page === 'imports') return loadImports();
  if (page === 'tasks') return loadTasks();
  if (page === 'quality') return loadQuality();
  if (page === 'monitoring') return loadMonitoring();
  if (page === 'heat') return loadHeat();
  if (page === 'sources') return loadSources();
  if (page === 'notifications') return loadNotificationsPage();
  if (page === 'team') return loadTeam();
  if (page === 'apiconsole') return loadApiConsole();
  if (page === 'targeted') return loadTargetedWatch();
  if (page === 'settings') return loadSettings();
}

async function loadOverview() {
  const [stats, events, sources, config] = await Promise.all([
    api('/dashboard/stats'), api('/events?limit=8&important_only=true'), api('/source-states'), api('/system/config')
  ]);
  Object.assign(state, {stats, events, sources, config});
  renderOverviewMetrics(stats);
  renderTrend(stats.trend);
  renderDonut(stats.source_breakdown);
  const recentFilters = $$('.activity-tabs button');
  function selectRecent(button) {
    recentFilters.forEach(el => el.setAttribute('aria-pressed', String(el === button)));
    const kind = button.dataset.recent;
    renderRecentEvents(kind === 'all' ? events : events.filter(event => event.event_type === kind), kind !== 'all');
  }
  recentFilters.forEach(button => { button.onclick = () => selectRecent(button); });
  selectRecent(recentFilters.find(el => el.getAttribute('aria-pressed') === 'true') || recentFilters[0]);
  renderOverviewSources(sources, config);
  renderConfigWarning(config);
  updateNavBadges(stats);
}

function metricIcon(type) {
  const icons = {
    software: '<svg viewBox="0 0 24 24"><path d="m4 5 8-3 8 3-8 3-8-3Zm0 6 8 3 8-3M4 17l8 3 8-3"/></svg>',
    new: '<svg viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></svg>',
    update: '<svg viewBox="0 0 24 24"><path d="M20 6v6h-6M4 18v-6h6M18.5 9A7 7 0 0 0 6 6.5L4 9m2 6a7 7 0 0 0 12.5 2.5L20 15"/></svg>',
    health: '<svg viewBox="0 0 24 24"><path d="M3 12h4l2-7 4 14 2-7h6"/></svg>',
    server: '<svg viewBox="0 0 24 24"><path d="M4 5h16v6H4zM4 13h16v6H4Z"/><path d="M7 8h.6M7 16h.6"/></svg>',
    gauge: '<svg viewBox="0 0 24 24"><path d="M4.5 13.5a7.5 7.5 0 1 1 15 0"/><path d="M12 13.5 15.4 9.2"/></svg>',
    mail: '<svg viewBox="0 0 24 24"><path d="M4 6h16v12H4Z"/><path d="m4.5 7.5 7.5 5.5 7.5-5.5"/></svg>'
  }; return icons[type];
}
function renderOverviewMetrics(stats) {
  const trend = stats.trend || [];
  const sum = key => trend.reduce((n, row) => n + (Number(row[key]) || 0), 0);
  $('#trend-summary').textContent = `近 14 天 · 新软件 ${compactNumber(sum('new'))} · 版本更新 ${compactNumber(sum('updates'))}`;
  const items = [
    {label:'软件实体', value:stats.total_software, foot:`${compactNumber(stats.total_listings)} 个商店条目`, type:'software', color:'var(--primary)', soft:'var(--primary-soft)'},
    {label:'今日新软件', value:stats.new_today, foot:'首次进入雷达的条目', type:'new', color:'var(--green)', soft:'var(--green-soft)'},
    {label:'今日版本更新', value:stats.updates_today, foot:`近 7 天 ${compactNumber(stats.events_7d)} 条动态`, type:'update', color:'var(--cyan)', soft:'var(--cyan-soft)'},
    {label:'数据源在线', value:`${stats.active_sources}/${stats.source_total}`, foot:`通知成功率 ${stats.notification_success_rate}%`, type:'health', color:'var(--orange)', soft:'var(--orange-soft)'}
  ];
  function indicator(type) {
    if (type === 'health') {
      const percent = stats.source_total ? Math.min(100, 100 * stats.active_sources / stats.source_total) : 0;
      return `<span class="source-meter" aria-hidden="true"><i style="width:${percent}%"></i></span>`;
    }
    if (!['new','update'].includes(type)) return '';
    const values = trend.map(row => Number(row[type === 'new' ? 'new' : 'updates']) || 0);
    const peak = Math.max(...values, 1);
    return `<span class="micro-bars ${type}" aria-hidden="true">${values.map(n => `<i style="height:${n / peak * 100}%"></i>`).join('')}</span>`;
  }
  $('#overview-metrics').innerHTML = items.map(item => `<article class="metric-card" style="--metric-color:${item.color};--metric-soft:${item.soft}"><div class="metric-top"><span class="metric-label">${item.label}</span><span class="metric-icon">${metricIcon(item.type)}</span></div><strong class="metric-value">${typeof item.value === 'number' ? compactNumber(item.value) : item.value}</strong>${indicator(item.type)}<div class="metric-foot">${item.foot}</div></article>`).join('');
}

let trendChart = null;
// 卡片头部的 HTML 图例仅在小屏会被 CSS 隐藏，此时改用图表内置图例
function closeMobileMenu() {
  if (!document.body.classList.contains('sidebar-open')) return;
  document.body.classList.remove('sidebar-open');
  $('.main-column').inert = false;
  $('#sidebar').inert = true;
  $('#mobile-menu').setAttribute('aria-label', '打开菜单');
  $('#mobile-menu').setAttribute('aria-expanded', 'false');
  $('#mobile-menu').focus({preventScroll:true});
}

function dismissMobileNavigation() {
  if (document.body.classList.contains('sidebar-open')) {
    closeMobileMenu();
    return true;
  }
  if (document.activeElement === $('#global-search') && matchMedia('(max-width: 880px)').matches) {
    $('#search-results').hidden = true;
    $('#global-search').blur();
    return true;
  }
  return false;
}

function trendLegendShown() {
  return window.matchMedia('(max-width: 760px)').matches;
}
function renderTrend(data) {
  const el = $('#trend-chart');
  if (trendChart) { trendChart.dispose(); trendChart = null; }
  el.replaceChildren();
  const empty = !data?.some(d => Number(d.new) > 0 || Number(d.updates) > 0);
  el.classList.toggle('trend-empty', empty);
  window._lastTrendData = data;
  if (empty) {
    el.textContent = data?.length ? '近 14 天没有新增软件或版本更新' : '暂无趋势数据';
    return;
  }
  const dates = data.map(d => String(d.date || '').slice(5).replace('-', '/'));
  const newVals = data.map(d => Number(d.new) || 0);
  const updVals = data.map(d => Number(d.updates) || 0);
  const palette = getComputedStyle(document.documentElement);
  const dark = document.documentElement.dataset.theme === 'dark';
  const C_NEW = palette.getPropertyValue('--chart-1').trim();
  const C_UPD = palette.getPropertyValue('--chart-2').trim();
  const AXIS_TEXT = palette.getPropertyValue('--muted').trim();

  trendChart = echarts.init(el);
  const legendShown = trendLegendShown();
  const gradient = color => ({
    type: 'linear', x: 0, y: 0, x2: 0, y2: 1,
    colorStops: [{offset: 0, color}, {offset: 1, color: color + '99'}]
  });
  trendChart.setOption({
    animationDuration: 320,
    animation: !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches,
    color: [C_NEW, C_UPD],
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'shadow' },
      backgroundColor: palette.getPropertyValue('--surface').trim(),
      borderColor: dark ? '#27375c' : '#e5e5ea',
      borderWidth: 1,
      borderRadius: 8,
      padding: [10, 14],
      shadowBlur: 12,
      shadowColor: dark ? 'rgba(0, 0, 0, 0.4)' : 'rgba(15, 23, 42, 0.12)',
      textStyle: { fontSize: 13, color: dark ? '#e7edf8' : '#1d1d2b' },
    },
    legend: {
      top: 0, right: 0,
      icon: 'circle',
      itemWidth: 8, itemHeight: 8,
      itemGap: 18,
      textStyle: { fontSize: 13, color: AXIS_TEXT },
      show: legendShown,
    },
    grid: { left: 16, right: 16, top: legendShown ? 44 : 22, bottom: 16, containLabel: true },
    xAxis: {
      type: 'category',
      data: dates,
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: {
        fontSize: 12.5, color: AXIS_TEXT,
        fontWeight: 400,
        // 日期较密时每隔一天显示一个刻度
        interval: 'auto', hideOverlap: true,
      },
    },
    yAxis: {
      type: 'value',
      min: 0,
      minInterval: 1,
      splitLine: { show: true, lineStyle: { color: dark ? 'rgba(148,163,184,.1)' : 'rgba(0,0,0,.055)', width: 1 } },
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: { fontSize: 12.5, color: AXIS_TEXT },
    },
    series: [
      {
        name: '新软件', data: newVals, type: dark ? 'line' : 'bar',
        smooth: false, symbolSize: 5, showSymbol: false, z: 4,
        lineStyle: {width: 2, shadowBlur: 8, shadowColor: C_NEW},
        areaStyle: dark ? {color: gradient(C_NEW), opacity: .12} : undefined,
        barMaxWidth: 14, itemStyle: {color: dark ? C_NEW : gradient(C_NEW), borderRadius: [7,7,3,3]},
        showBackground: !dark, backgroundStyle: {color: 'rgba(0,0,0,.025)', borderRadius: 8}
      },
      {
        name: '版本更新', type: 'bar', data: updVals, barMaxWidth: dark ? 24 : 14,
        barGap: '24%', itemStyle: {color: gradient(C_UPD), borderRadius: dark ? [3,3,0,0] : [7,7,3,3]},
        showBackground: !dark, backgroundStyle: {color: 'rgba(0,0,0,.025)', borderRadius: 8}
      }
    ],
  });
  if (!window._trendResizeBound) {
    window.addEventListener('resize', () => {
      if (!trendChart) return;
      trendChart.setOption({ legend: { show: trendLegendShown() }, grid: { top: trendLegendShown() ? 44 : 22 } });
      trendChart.resize();
    });
    window._trendResizeBound = true;
  }
}

function renderDonut(rows) {
  window._lastDonutRows = rows;
  const total = rows.reduce((sum,row)=>sum+row.count,0);
  const colors = ['var(--chart-2)', '#9675ed', '#479cef', 'var(--chart-1)', '#cc9a45'];
  let offset = 0;
  const segments = rows.map((row, index) => {
    const fraction = total ? 100 * row.count / total : 0;
    const arc = `<path d="M10 94 A84 84 0 0 1 178 94" pathLength="100" stroke="${colors[index % colors.length]}" stroke-dasharray="${fraction} 100" stroke-dashoffset="${-offset}"/>`;
    offset += fraction;
    return arc;
  });
  $('#source-donut').innerHTML = `<svg viewBox="0 0 188 104" aria-hidden="true" fill="none" stroke-width="15">
    <path d="M10 94 A84 84 0 0 1 178 94" stroke="var(--line)"/>${segments.join('')}
    <path d="M26 94 A68 68 0 0 1 162 94" stroke="var(--line-strong)" stroke-width="2" stroke-dasharray="2 4"/>
    </svg><span><small>目录条目</small>${compactNumber(total)}</span>`;
  $('#source-legend').innerHTML = rows.map((row,index)=>`<div class="donut-item"><i style="background:${colors[index % colors.length]}"></i><span>${escapeHtml(SOURCE_NAMES[row.source] || row.source)}</span><strong>${compactNumber(row.count)}</strong></div>`).join('') || '<div class="empty-state">暂无数据</div>';
}

function renderRecentEvents(events, filtered = false) {
  $('#recent-events').innerHTML = events.length ? events.map(event => {
    const isMonitor = event.kind === 'monitor';
    const item = isMonitor ? event.item : event.listing;
    const cls = EVENT_CLASS[event.event_type] || 'meta';
    const icon = event.event_type === 'store_first_seen' ? '+' : event.event_type === 'store_version_changed' ? '↗' : '≡';
    const detail = event.event_type === 'store_version_changed' ? `${event.old_version || '—'} → ${event.new_version || '未知'}` : isMonitor ? '监控库更新' : `${SOURCE_NAMES[item.source] || item.source} · ${eventVersion(event) || '版本未知'}${event.source_status ? ` · ${event.source_status}` : ''}`;
    return `<div class="activity-item" data-event-id="${event.id}"><span class="event-icon ${cls}">${icon}</span><div class="activity-copy"><strong>${escapeHtml(item.name)}</strong><p>${escapeHtml(detail)}</p></div><span class="badge ${cls}">${escapeHtml(EVENT_NAMES[event.event_type] || event.event_type)}</span><span class="activity-time">${escapeHtml(relativeTime(event.created_at))}</span></div>`;
  }).join('') : filtered ? '<div class="empty-state">最近的动态中没有此类型</div>' : '<div class="empty-state">暂无动态。首次成功采集只建立基线，第二次开始才会产生事件。</div>';
  $$('.activity-item', $('#recent-events')).forEach((el,index) => {
    const event = events[index];
    // Monitor-library events have no listing; only store events open the evidence drawer.
    if (event && event.kind !== 'monitor') { el.classList.add('clickable');
      el.setAttribute('role', 'button');
      el.tabIndex = 0;
      el.addEventListener('keydown', e => {
        if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); el.click(); }
      });
      el.addEventListener('click', () => openDetail(event.listing, event)); }
  });
}

function renderOverviewSources(sources, config) {
  const sourceMap = Object.fromEntries(sources.map(row => [row.source,row]));
  $('#overview-sources').innerHTML = Object.entries(config.sources).map(([source,cfg]) => {
    const row = sourceMap[source]; const lastOk = parseInstant(row?.last_success_at); const healthy = lastOk && Date.now() - lastOk.getTime() < cfg.interval_minutes*60*1000*3;
    const cls = row?.consecutive_failures ? 'failed' : row?.baseline_completed_at && healthy ? 'healthy' : 'waiting';
    const label = row?.consecutive_failures ? `${row.consecutive_failures} 次连续失败` : row?.baseline_completed_at ? '基线已建立' : '等待首次基线';
    const score = row?.health_score;
    const measured = Number.isFinite(score) && (row.last_success_at || row.last_probe_at || row.consecutive_failures);
    return `<div class="source-health-item"><div class="source-health-top"><span class="source-health-name"><i class="source-logo ${source}">${SOURCE_SHORT[source] || source}</i>${SOURCE_NAMES[source] || source}</span><i class="status-dot ${cls}"></i></div><small>${label} · 最近成功 ${relativeTime(row?.last_success_at)}</small>${measured ? `<div class="score-line"><div class="progress"><span style="width:${Math.min(100, Math.max(0, score))}%"></span></div><b>${score} 分</b></div>` : ''}</div>`;
  }).join('');
}
function renderConfigWarning(config) {
  const banner = $('#config-warning');
  if (!config.warnings?.length) { banner.hidden = true; return; }
  banner.hidden = false; $('#config-warning-text').textContent = config.warnings.join('；');
}
function updateNavBadges(stats) {
  const event = $('#nav-event-badge'); event.textContent = Number(stats.new_today||0) + Number(stats.updates_today||0); event.hidden = !Number(event.textContent);
  const notify = $('#nav-notify-badge'); notify.textContent = stats.notifications_pending; notify.hidden = !stats.notifications_pending;
}

let eventsOffset = 0;
// 最近一次成功渲染的页：翻页请求失败时把 offset 回滚到这里，
// 否则页码标签与实际 offset 失配，且重试「下一页」会直接跳过该页。
// 筛选/刷新/搜索等重置加载失败也回滚到这里，因此重置时必须同步归零，
// 避免回滚到旧筛选窗口的页码。
let eventsLastGoodOffset = 0;
let eventsLastGoodHasNext = true;
let eventsRequest = 0;
let eventsSince = null;
let eventsUntil = null;
const EVENTS_PAGE_SIZE = 50;
async function loadDiscoveryStatus() {
  try {
    const data = await api('/discovery/status');
    const names = {fresh:'巡检正常', stale:'巡检超时', blocked:'采集受阻', paused:'已暂停', baseline:'建立基线中', unknown:'缺少完整巡检证据', degraded:'巡检异常'};
    $('#discovery-summary').textContent = `近 24 小时 ${data.new_24h} 条新发现 · ${data.fresh_sources}/${data.sources.length} 个来源巡检正常 · 更新于 ${formatDate(data.as_of)}`;
    $('#discovery-sources').innerHTML = data.sources.map(row => {
      const manual = row.manual_discoveries === true;
      const status = manual ? '手动导入' : (names[row.status] || row.status);
      const recent = manual ? row.last_discovery_import_at : row.last_complete_at;
      const note = manual ? (row.last_discovery_checked_at ? `名单确认 ${formatDate(row.last_discovery_checked_at)}` : '尚未导入新软件名单') : (row.last_complete_started_at ? `开始于 ${formatDate(row.last_complete_started_at)}` : '等待完整列表证据');
      const cadence = manual ? '按名单导入' : `${row.interval_minutes} 分钟 / ${row.walk_duration_minutes ?? '—'} 分钟`;
      return `<tr><td>${sourceBadge(row.source)}${row.monitor_mode === 'version_only' ? `<small class="table-sub">版本目录 ${row.inventory_count} · 已有基线版本 ${row.version_baseline_count}</small>` : ''}</td><td><span class="badge ${manual ? (recent ? 'succeeded' : 'waiting') : (row.status === 'fresh' ? 'succeeded' : 'waiting')}">${escapeHtml(status)}</span></td><td>${recent ? formatDate(recent) : '暂无'}<small class="table-sub">${note}</small></td><td>${cadence}</td><td>${manual ? row.new_24h : (row.monitor_mode === 'version_only' ? '仅监控版本' : row.new_24h)}</td><td>${row.pending_first_seen || 0}${row.oldest_pending_first_seen_at ? `<small class="table-sub">最早 ${formatDate(row.oldest_pending_first_seen_at)}</small>` : ''}</td></tr>`;
    }).join('');
    const delivery = data.delivery;
    $('#discovery-delivery').textContent = delivery ? `通知链路：${delivery.notifier_fresh ? '心跳正常' : '心跳缺失，需要恢复'} · 待发送 ${delivery.pending} 条（最老 ${formatSeconds(delivery.oldest_pending_age_seconds)}） · 近 24 小时发送样本中 ${delivery.late_24h} 条曾等待超过 60 秒${delivery.truncated ? '（最近一万条样本）' : ''}` : '通知及时性暂无数据';
  } catch (error) {
    $('#discovery-summary').textContent = '发现时效加载失败，请点击刷新重试';
    $('#discovery-sources').innerHTML = '<tr><td colspan="6" class="empty-state">暂时无法确认采集时效</td></tr>';
    $('#discovery-delivery').textContent = '暂时无法确认通知链路，请刷新重试';
  }
}
async function importYingyongbaoDaily(file) {
  if (!file) return;
  const button = $('#yingyongbao-import');
  const result = $('#yingyongbao-import-result');
  setLoading(button, true);
  result.textContent = '正在校验并导入应用宝核对表，请勿重复上传…';
  try {
    const form = new FormData(); form.append('file', file);
    const data = await api('/yingyongbao/imports', {method:'POST', body:form});
    const summary = data.snapshot.summary;
    const created = data.duplicate ? 0 : summary.events_created;
    const hasBreakdown = Number.isInteger(summary.version_events_created) && Number.isInteger(summary.metadata_events_created);
    const versions = data.duplicate ? 0 : summary.version_events_created;
    const metadata = data.duplicate ? 0 : summary.metadata_events_created;
    const createdText = `${created} 条动态${hasBreakdown ? `（${versions} 条版本更新，${metadata} 条同版本上游更新）` : ''}`;
    const reusedText = summary.mapping_revision ? `本批沿用 ${summary.events_reused || 0} 条已有动态，华军映射按已核对名单返回。` : '';
    result.textContent = `${data.duplicate ? '此表已导入，未重复生成动态' : '导入完成'}：${summary.rows} 条核对记录，${summary.packages} 个应用，本次新增 ${createdText}。${reusedText}核对时间：${formatDate(data.snapshot.checked_at)}。`;
    $('#events-source').value = 'yingyongbao';
    $('#events-type').value = '';
    $('#events-important-only').checked = false;
    $('#events-query').value = ''; $('#events-range').value = '';
    try {
      if (await loadEvents() === false) throw new Error('动态列表未能刷新，请重试');
    } catch (error) {
      toast('数据已入库，动态刷新失败', `请点击刷新查看：${error.message}`, 'error');
      return;
    }
    toast('应用宝核对表已入库', data.duplicate ? '同一份表不会重复生成动态' : `新增 ${createdText}`, 'success');
  } catch (error) {
    result.textContent = `导入失败：${error.message}`;
    toast('应用宝导入失败', error.message, 'error');
  } finally { setLoading(button, false); $('#yingyongbao-file').value = ''; }
}

async function importYingyongbaoDiscoveries(file) {
  if (!file) return;
  const button = $('#yingyongbao-discovery-import');
  const result = $('#yingyongbao-discovery-result');
  setLoading(button, true);
  result.textContent = '正在校验并导入应用宝新软件名单，请勿重复上传…';
  try {
    const form = new FormData(); form.append('file', file);
    const data = await api('/yingyongbao/discoveries/imports', {method:'POST', body:form});
    const summary = data.snapshot.summary;
    const created = data.duplicate ? 0 : summary.events_created;
    const announced = data.duplicate ? (summary.announcement_packages ?? summary.packages) : (summary.already_announced || 0);
    const baselineText = summary.baseline_packages ? `其中 ${summary.baseline_packages} 个存量应用仅建立基线，不发布新发现。` : '';
    const typeText = summary.mapping_type_overrides ? `${summary.mapping_type_overrides} 项页面类型按本次原表保存。` : '';
    result.textContent = `${data.duplicate ? '此名单已导入，未重复发布' : '新软件名单导入完成'}：${summary.packages} 个应用，本次新增 ${created} 条新软件动态，${announced} 个应用此前已发布。${baselineText}${typeText}确认日期：${formatDate(data.snapshot.checked_at)}。`;
    $('#events-source').value = 'yingyongbao';
    $('#events-type').value = 'store_first_seen';
    $('#events-important-only').checked = false;
    $('#events-query').value = ''; $('#events-range').value = '';
    try {
      if (await loadEvents() === false) throw new Error('动态列表未能刷新，请重试');
    } catch (error) {
      toast('新软件名单已入库，动态刷新失败', `请点击刷新查看：${error.message}`, 'error');
      return;
    }
    toast('应用宝新软件名单已入库', `本次新增 ${created} 条新软件动态`, 'success');
  } catch (error) {
    result.textContent = `新软件名单导入失败：${error.message}`;
    toast('应用宝新软件导入失败', error.message, 'error');
  } finally { setLoading(button, false); $('#yingyongbao-discovery-file').value = ''; }
}

async function loadEvents(keepPage = false) {
  $('#events-type').syncTabs?.();
  if (keepPage !== true) {
    eventsOffset = 0;
    eventsLastGoodOffset = 0;
    eventsLastGoodHasNext = true;
    eventsUntil = new Date().toISOString();
    const hours = Number($('#events-range').value);
    eventsSince = hours ? new Date(Date.now() - hours * 3600000).toISOString() : null;
  }
  const request = ++eventsRequest;
  const offset = eventsOffset;
  const params = new URLSearchParams({limit:String(EVENTS_PAGE_SIZE + 1), offset:String(offset)});
  const q = $('#events-query').value.trim(); const source = $('#events-source').value; const type = $('#events-type').value;
  params.set('important_only', String($('#events-important-only').checked));
  if (q) params.set('q',q); if (source) params.set('source',source); if (type) params.set('event_type',type);
  if (eventsSince) params.set('since',eventsSince);
  if (eventsUntil) params.set('until',eventsUntil);
  $('#events-meta').textContent = '正在加载…';
  state.events = [];
  $('#events-table').innerHTML = '<tr><td colspan="7" class="empty-state">正在加载…</td></tr>';
  $('#events-prev').disabled = true; $('#events-next').disabled = true;
  // Auxiliary panels must not prevent the event list from rendering.
  void loadDiscoveryStatus();
  void loadVersionCandidates().catch(() => {
    $('#candidate-table').innerHTML = '<tr><td colspan="7" class="empty-state">待确认版本加载失败，可单独刷新重试</td></tr>';
  });
  try {
    const rows = await api(`/events?${params}`);
    if (request !== eventsRequest) return false;
    state.events = rows.slice(0, EVENTS_PAGE_SIZE); renderEventsTable();
    eventsLastGoodOffset = offset;
    eventsLastGoodHasNext = rows.length > EVENTS_PAGE_SIZE;
    $('#events-meta').textContent = rows.length ? `显示第 ${offset+1}–${offset+state.events.length} 条动态` : '没有匹配的动态';
    $('#events-page').textContent = `第 ${Math.floor(offset / EVENTS_PAGE_SIZE)+1} 页`;
    $('#events-prev').disabled = offset === 0;
    $('#events-next').disabled = rows.length <= EVENTS_PAGE_SIZE;
    return true;
  } catch (error) {
    if (request !== eventsRequest) return false;
    // 失败时回到上一张成功渲染的页并恢复双按钮：offset 停在失败页会让
    // 页码标签失真，且用户重试「下一页」会跳过这页（此前下一页还被
    // 永久禁用，只能靠上一页或刷新逃生）。重置加载的 lastGood 已在
    // 上面归零，这里对翻页失败与筛选/刷新失败统一成立。
    eventsOffset = eventsLastGoodOffset;
    state.events = [];
    // loadEvents 自吞错误（不向上抛），页面进入/筛选/翻页的失败提示都靠这里；
    // 不提示时用户只看到表格错误行，不知道翻页已经失败。
    toast('动态加载失败', error.message, 'error');
    $('#events-meta').textContent = '加载失败，可点击刷新或再次翻页重试';
    $('#events-table').innerHTML = '<tr><td colspan="7" class="empty-state">动态加载失败，请刷新重试</td></tr>';
    $('#events-page').textContent = `第 ${Math.floor(eventsOffset / EVENTS_PAGE_SIZE)+1} 页`;
    $('#events-prev').disabled = eventsOffset === 0;
    $('#events-next').disabled = !eventsLastGoodHasNext;
    return false;
  }
}
async function loadVersionCandidates() {
  const rows = await api('/version-candidates?limit=200');
  $('#candidate-table').innerHTML = rows.length ? rows.map(row => `<tr><td><span class="badge ${row.status==='conflict'?'failed':'waiting'}">${row.status==='conflict'?'来源冲突':'待确认'}</span></td><td><strong>${escapeHtml(row.name)}</strong><small class="table-sub">${escapeHtml(row.store_item_id)}</small></td><td><span class="version-change">${escapeHtml(row.old_version||'—')} → ${escapeHtml(row.candidate_version)}</span></td><td>${escapeHtml(SOURCE_NAMES[row.source]||row.source)}</td><td>${row.age_hours>=72?`<strong class="error-text">${row.age_hours} 小时</strong>`:`${row.age_hours} 小时`}</td><td>${row.matching_detail_count}/${row.detail_observation_count} 匹配 · ${row.observation_count} 次观测</td><td title="${escapeHtml(row.last_observed_at)}">${escapeHtml(relativeTime(row.last_observed_at))}</td></tr>`).join('') : '<tr><td colspan="7" class="empty-state">没有待确认版本</td></tr>';
}
function manualImportNote(event) {
  if (!event.manual_import_id) return '';
  if (event.event_type === 'store_first_seen') return ['新软件名单导入',event.source_status,event.source_page_type].filter(Boolean).join(' · ');
  return event.event_type === 'store_metadata_changed' ? '每日核对表导入 · 版本未变，上游当日更新' : '每日核对表导入';
}
function eventVersion(event) {
  if (event.manual_import_id && event.event_type === 'store_first_seen') return event.new_version || null;
  return event.new_version || event.listing?.version_claimed || null;
}
function renderEventsTable() {
  $('#events-meta').textContent = `显示 ${state.events.length} 条动态`;
  $('#events-table').innerHTML = state.events.length ? state.events.map((event,index) => {
    if (event.kind === 'monitor') {
      const version = `<span class="version-change">${escapeHtml(event.old_version || '—')} <i>→</i> ${escapeHtml(event.new_version || '未知')}</span>`;
      const cell = `<div class="software-cell"><span class="software-icon">${escapeHtml(initials(event.item.name))}</span><div><strong>${escapeHtml(event.item.name)}</strong><small>${escapeHtml(event.item.publisher || '监控库更新')}</small></div></div>`;
      const action = event.acknowledged_at
        ? `<span class="badge succeeded" title="${escapeHtml(event.acknowledged_by||'')} ${formatDate(event.acknowledged_at)}">已确认</span>`
        : `<button type="button" class="button subtle" data-ack-event="${escapeHtml(event.check_id)}">确认</button>`;
      return `<tr data-index="${index}"><td>${eventBadge(event.event_type)}</td><td>${cell}</td><td>${version}</td><td><span class="badge source">监控库</span></td><td>—</td><td title="${escapeHtml(event.created_at)}">${formatDate(event.created_at)}</td><td>${action}</td></tr>`;
    }
    const item = event.listing;
    const version = event.event_type === 'store_version_changed' ? `<span class="version-change">${escapeHtml(event.old_version || '—')} <i>→</i> ${escapeHtml(event.new_version || '未知')}</span>` : escapeHtml(eventVersion(event) || '未知');
    // 详情页状态预标注：dead/placeholder 直接在动态列表里亮徽标，用户不必点开
    // 详情抽屉才发现链接已失效（live 不标注，避免每行都挂绿色"可追溯"噪音）。
    const verificationNote = event.manual_import_id ? `<small class="table-sub">${escapeHtml(manualImportNote(event))}</small>` : event.event_type === 'store_first_seen' ? `<small class="table-sub">详情核验：${item.detail_verified_at ? formatDate(item.detail_verified_at) : '暂无成功记录'}</small>` : '';
    const detailBadge = item.detail_url_state === 'dead' || item.detail_url_state === 'placeholder' ? detailStateBadge(item.detail_url_state) : '';
    return `<tr data-index="${index}"><td>${eventBadge(event.event_type)}</td><td><div class="software-cell">${softwareIcon(item)}<div><strong>${escapeHtml(item.name)}</strong><small>${escapeHtml(item.publisher_claimed || '开发商未知')}</small>${detailBadge}${verificationNote}</div></div></td><td>${version}</td><td>${sourceBadge(item.source)}</td><td>${escapeHtml(categoryDisplay(item))}</td><td title="${escapeHtml(event.created_at)}">${formatDate(event.created_at)}</td><td><button class="row-action" aria-label="查看详情">›</button></td></tr>`;
  }).join('') : '<tr><td class="empty-state" colspan="7">没有匹配的动态</td></tr>';
  $$('tr[data-index]', $('#events-table')).forEach(row => { row.classList.add('clickable'); row.addEventListener('click', () => { const event = state.events[Number(row.dataset.index)]; if (event.kind !== 'monitor') openDetail(event.listing,event); }); });
  $$('[data-ack-event]', $('#events-table')).forEach(btn => btn.addEventListener('click', async (e) => {
    e.stopPropagation();
    // keepPage：确认某次更新后应停留在当前页，跳回第 1 页会丢掉用户翻到的位置。
    try { await api(`/library/checks/${btn.dataset.ackEvent}/acknowledge`, {method:'POST'}); toast('已确认该次更新','','success'); loadEvents(true); }
    catch (err) { toast('确认失败', err.message, 'error'); }
  }));
}

async function loadCatalog() {
  const params = new URLSearchParams({limit:'500'});
  state.catalogDedupShown = undefined;
  const q = $('#catalog-query').value.trim(); const source = $('#catalog-source').value; const active = $('#catalog-active').value; const detail = $('#catalog-detail').value;
  if (q) params.set('q',q); if (source) params.set('source',source); if (active) params.set('active',active); if (detail) params.set('detail_state',detail);
  state.catalogRaw = await api(`/listings?${params}`);
  state.catalogOffset = 500;
  renderCatalog();
}
function dedupeListings(rows) {
  // 归并键：优先 DB 归一化名称（吃空格/标点/大小写变体，如 BD Sizer vs
  // BDSizer、天龙八部:归来 vs 天龙八部·归来），无则本地降级处理。
  const normFor = r => {
    let n = (r.normalized_name || r.name || '').trim().toLowerCase();
    // 本地兜底：去空格 + 全角/半角标点转半角 + 去括号
    n = n.replace(/[\s\u3000]+/g, '').replace(/[：:·.。··]/g, '');
    return n;
  };
  const groups = new Map();
  const mainScore = x => (x.is_active?2:0) + (x.version_claimed?1:0);
  for (const r of rows) {
    const key = normFor(r);
    if (!groups.has(key)) { groups.set(key, {main: r, others: []}); continue; }
    const g = groups.get(key);
    if (mainScore(r) > mainScore(g.main)) { g.others.push(g.main); g.main = r; }
    else g.others.push(r);
  }
  return [...groups.values()].map(g => Object.assign({}, g.main, {_other_sources: g.others}));
}
// 审计 D11（2026-10-09）：腾讯 luban 的 category 是数字 id（官方导航实测映射，
// 2026-10-09 抓取自 pc.qq.com 首页分类导航），此前前端裸显数字。其余来源的
// category 本身就是可读名，不经映射。
const TENCENT_CATEGORY_NAMES = {"1":"聊天","2":"输入法","3":"浏览器","4":"下载","5":"视频","6":"音乐","7":"图片","8":"安全","9":"解压刻录","10":"系统","11":"驱动","12":"办公","13":"编程","14":"股票网银","15":"剪辑","16":"游戏","17":"网络","18":"桌面","99":"腾讯专区"};
function categoryDisplay(item) {
  const c = (item.category || "").trim();
  // 360 聚合位的 category 存的是「全部」，不是真实分类，按未知显示。
  if (!c || c === "全部") return "—";
  if (item.source === "tencent" && TENCENT_CATEGORY_NAMES[c]) return TENCENT_CATEGORY_NAMES[c];
  return c;
}
function detailStateBadge(state) {
  return {live: `\u003cspan class="badge succeeded"\u003e可追溯\u003c/span\u003e`, dead: `\u003cspan class="badge failed" title="详情页曾验证为 404（可能已下架），原始快照仍保存在证据仓库"\u003e详情已失效\u003c/span\u003e`, placeholder: `\u003cspan class="badge meta" title="商店推荐位条目，无公开详情页"\u003e占位条目\u003c/span\u003e`}[state] || '';
}
function renderCatalog() {
  const raw = state.catalogRaw || [];
  const deduped = dedupeListings(raw);
  state.catalogDeduped = deduped;
  const pageSize = 200;
  const shown = deduped.slice(0, state.catalogDedupShown || pageSize);
  $('#catalog-meta').textContent = `合并显示 ${deduped.length} 个软件（原始 ${raw.length} 条记录已去重）`;
  const loadMore = deduped.length > shown.length
    ? `<tr><td class="empty-state" colspan="9"><button class="button subtle" id="catalog-load-more">加载更多（剩余 ${deduped.length - shown.length}）</button></td></tr>`
    : '';
  $('#catalog-table').innerHTML = shown.length ? shown.map((item,index)=>{
    const extra = item._other_sources || [];
    const extrasHtml = extra.length ? `<span class="catalog-extra-sources" title="${escapeHtml(extra.map(e=>`${SOURCE_NAMES[e.source]||e.source}:${e.version_claimed||'最新'}`).join(' · '))}">+${extra.length} 条来源</span>` : '';
    return `<tr data-index="${index}"><td><div class="software-cell">${softwareIcon(item)}<div><strong>${escapeHtml(item.name)}</strong><small>${escapeHtml(item.publisher_claimed || '开发商未知')}</small></div></div></td><td><strong>${escapeHtml(item.version_claimed || '未知')}</strong></td><td>${sourceBadge(item.source)}${extrasHtml}</td><td>${escapeHtml(categoryDisplay(item))}</td><td>${formatDate(item.store_date,false)}</td><td title="${escapeHtml(item.detail_verified_at||'详情版本尚未成功校验')}">${item.detail_verified_at?escapeHtml(relativeTime(item.detail_verified_at)):'未验证'}</td><td>${escapeHtml(relativeTime(item.last_seen_at))}</td><td>${statusBadge(item.is_active ? 'active' : 'inactive')}</td><td>${detailStateBadge(item.detail_url_state)}</td></tr>`;
  }).join('') + loadMore : '<tr><td class="empty-state" colspan="9">暂无软件条目</td></tr>';
  $$('tr[data-index]', $('#catalog-table')).forEach(row => { row.classList.add('clickable'); row.addEventListener('click', () => openDetail(deduped[Number(row.dataset.index)])); });
  const more = $('#catalog-load-more');
  if (more) more.addEventListener('click', () => { state.catalogDedupShown = (state.catalogDedupShown || pageSize) + pageSize; renderCatalog(); });
}

// CSV exports are capped at 10,000 scanned rows. Complete catalogs require
// paged API exports with limit/offset; show the cap rather than implying all rows.
async function exportCatalog() {
  const params = new URLSearchParams({dedup:'true'});
  const q = $('#catalog-query').value.trim(); const source = $('#catalog-source').value; const active = $('#catalog-active').value; const detail = $('#catalog-detail').value;
  if (q) params.set('q',q); if (source) params.set('source',source); if (active) params.set('active',active); if (detail) params.set('detail_state',detail);
  try {
    const csv = await api(`/listings/export?${params}`);
    const blob = new Blob(['\ufeff' + csv], {type: 'text/csv;charset=utf-8'});
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url; a.download = `listings_${Date.now()}.csv`;
    document.body.appendChild(a); a.click(); a.remove();
    URL.revokeObjectURL(url);
    toast('已导出 CSV', `${csv.trim().split('\n').length - 1} 行（单次最多 10,000 条，去重仅限本页）`, 'success');
  } catch (error) { toast('导出失败', error.message, 'error'); }
}

async function loadSources() {
  const [sources,runs,config,stats] = await Promise.all([api('/source-states'),api('/crawl-runs?limit=80'),api('/system/config'),api('/dashboard/stats')]);
  const summaryEntries = await Promise.all(Object.keys(config.sources).map(async source=>{
    try{return [source,await api(`/source-health/${source}/summary?hours=24`)];}catch(error){return [source,{error:error.message,state:sources.find(row=>row.source===source)}];}
  }));
  Object.assign(state,{sources,runs,config,stats,sourceSummaries:Object.fromEntries(summaryEntries)});
  const available=Object.keys(config.sources); if(!available.includes(state.selectedHealthSource))state.selectedHealthSource=available[0]||'tencent';
  $('#source-health-filter').value=state.selectedHealthSource;
  renderSourceHealthMetrics(); renderSourceCards(); renderCrawlRuns(); await loadSourceHealthHistory(state.selectedHealthSource);
}
function healthStatusBadge(status){return statusBadge(status||'unknown');}
function secondsRemaining(value){const date=parseInstant(value);if(!date)return 0;return Math.max(0,Math.ceil((date.getTime()-Date.now())/1000));}
function humanSeconds(value){const seconds=Math.max(0,Number(value||0));if(seconds<60)return `${seconds} 秒`;if(seconds<3600)return `${Math.ceil(seconds/60)} 分钟`;if(seconds<86400)return `${Math.ceil(seconds/3600)} 小时`;return `${Math.ceil(seconds/86400)} 天`;}
function renderSourceHealthMetrics(){
  const rows=state.sources||[]; const summaries=Object.values(state.sourceSummaries||{}).filter(x=>!x.error);
  const healthy=rows.filter(x=>x.health_status==='healthy').length; const cooling=rows.filter(x=>['cooldown','blocked','half_open'].includes(x.health_status)).length;
  const average=rows.length?Math.round(rows.reduce((sum,x)=>sum+Number(x.health_score||0),0)/rows.length):0;
  const rates=summaries.map(x=>x.success_rate).filter(x=>x!==null&&x!==undefined); const success=rates.length?Math.round(rates.reduce((a,b)=>a+b,0)/rates.length*10)/10:'—';
  $('#source-health-metrics').innerHTML=[{l:'健康来源',v:`${healthy}/${rows.length}`},{l:'冷却 / 阻断',v:cooling},{l:'平均健康分',v:average},{l:'24h 检测成功率',v:success==='—'?'—':`${success}%`}].map(x=>`<div class="mini-metric"><span>${x.l}</span><strong>${x.v}</strong></div>`).join('');
}
function sourceAlert(row){
  if(!row)return ['等待首次检测',''];
  if(row.health_status==='cooldown')return [`冷却剩余 ${humanSeconds(secondsRemaining(row.cooldown_until))} · ${row.cooldown_reason||'自动熔断'}`,'is-warning'];
  if(row.health_status==='blocked')return [`访问已阻断 · ${row.cooldown_reason||row.last_error||'等待管理员处理'}`,'is-critical'];
  if(row.health_status==='degraded')return [`来源降级 · ${row.last_error||'错误率升高，已自动降速'}`,'is-warning'];
  if(row.health_status==='half_open')return [`半开恢复 · 仅放行 ${row.half_open_remaining||0} 个探测额度`,'is-warning'];
  if(row.health_status==='disabled')return ['来源已停用，不会执行采集或探测','is-critical'];
  if(row.health_status==='maintenance')return ['维护模式，不会执行自动任务','is-warning'];
  return [`最近探测 ${relativeTime(row.last_probe_at)} · ${row.last_probe_records||0} 条业务记录`,''];
}
function renderSourceCards() {
  const states = Object.fromEntries(state.sources.map(s=>[s.source,s]));
  const breakdown = Object.fromEntries(state.stats.source_breakdown.map(s=>[s.source,s.count]));
  $('#source-cards').innerHTML = Object.entries(state.config.sources).map(([source,cfg])=>{
    const row = states[source]; const latest = state.runs.find(run=>run.source===source); const ready = !!row?.baseline_completed_at; const summary=state.sourceSummaries[source]||{};
    const [alert,alertClass]=sourceAlert(row); const score=Math.round(row?.health_score||0); const successRate=summary.success_rate===null||summary.success_rate===undefined?'—':`${summary.success_rate}%`;
    const canHalfOpen=['cooldown','blocked','degraded'].includes(row?.health_status);
    return `<article class="card source-card"><div class="source-card-top"><div class="source-card-title"><span class="source-logo ${source}">${SOURCE_SHORT[source] || source}</span><div><strong>${SOURCE_NAMES[source] || source}</strong><small>${cfg.enabled?'配置启用':'环境关闭'} · 正常周期 ${cfg.interval_minutes} 分钟</small></div></div><div class="source-card-health">${healthStatusBadge(row?.health_status)}<span class="badge source">${score} 分</span></div></div><div class="source-card-score"><span>健康度</span><div class="progress"><span style="width:${score}%"></span></div><strong>${score}%</strong></div><div class="source-card-alert ${alertClass}" title="${escapeHtml(alert)}">${escapeHtml(alert.slice(0,150))}</div><div class="source-card-stats"><div><span>目录条目</span><strong>${compactNumber(breakdown[source]||0)}</strong></div><div><span>24h 成功率</span><strong>${successRate}</strong></div><div><span>P95 延迟</span><strong>${summary.p95_latency_ms?formatLatency(summary.p95_latency_ms):'—'}</strong></div></div><div class="source-card-foot"><span>${ready ? `最近成功 ${relativeTime(row.last_success_at)}` : '首次成功后建立基线'} · ${Number(row?.current_rpm_limit)?.toFixed?.(1)||0} RPM</span><div class="source-card-actions"><button type="button" class="button subtle admin-only" data-action="probe-source" data-source="${source}">检测</button><button type="button" class="button subtle admin-only" data-action="crawl-source" data-source="${source}" ${cfg.enabled?'':'disabled'}>采集</button>${canHalfOpen?`<button type="button" class="button warning admin-only" data-action="half-open-source" data-source="${source}">半开</button>`:''}<button type="button" class="button subtle admin-only" data-action="configure-source" data-source="${source}">策略</button></div></div></article>`;
  }).join('');
  applyRoleVisibility();
}
function renderCrawlRuns() {
  $('#crawl-runs-table').innerHTML = state.runs.length ? state.runs.map(run=>`<tr><td>${sourceBadge(run.source)}</td><td>${statusBadge(run.status)}</td><td>${formatDate(run.started_at)}</td><td>${duration(run.started_at,run.finished_at)}</td><td>${run.fetched_count}</td><td>${run.new_count}</td><td>${run.changed_count}</td><td>${run.error_count}</td><td><span title="${escapeHtml(run.message||'')}">${escapeHtml((run.message||'—').slice(0,100))}</span></td></tr>`).join('') : '<tr><td class="empty-state" colspan="9">暂无采集记录</td></tr>';
}
let healthSeq = 0;
async function loadSourceHealthHistory(source){
  if(!source)return; // 该接口无「全部来源」聚合态，空值只会打出 /source-health//… 404
  state.selectedHealthSource=source;
  const seq=++healthSeq;
  const [samples,events]=await Promise.all([api(`/source-health/${source}/samples?hours=168&limit=300`),api(`/source-health/${source}/events?limit=100`)]);
  if(seq!==healthSeq)return;
  state.sourceHealthSamples=samples; state.sourceHealthEvents=events; renderSourceHealthHistory();
}
function renderSourceHealthHistory(){
  $('#source-health-table').innerHTML=state.sourceHealthSamples.length?state.sourceHealthSamples.map(row=>`<tr><td>${formatDate(row.created_at)}</td><td>${escapeHtml(STATUS_NAMES[row.probe_type]||row.probe_type)}</td><td>${healthStatusBadge(row.health_status)}</td><td>${row.http_status===null||row.http_status===undefined?'—':row.http_status}</td><td>${row.latency_ms===null||row.latency_ms===undefined?'—':formatLatency(row.latency_ms)}</td><td>${row.parsed_records||0}</td><td><span class="source-health-result ${row.success?'ok':'fail'}">${row.success?'✓ 可用':'× 失败'}</span></td><td><span class="error-text" title="${escapeHtml(row.error||'')}">${escapeHtml(row.error||'—')}</span></td></tr>`).join(''):'<tr><td class="empty-state" colspan="8">暂无可用性检测记录</td></tr>';
  $('#source-health-events-table').innerHTML=state.sourceHealthEvents.length?state.sourceHealthEvents.map(row=>`<tr><td>${formatDate(row.created_at)}</td><td>${row.old_status?healthStatusBadge(row.old_status):''} <span>→</span> ${healthStatusBadge(row.new_status)}</td><td><span title="${escapeHtml(row.reason)}">${escapeHtml(row.reason.slice(0,180))}</span></td></tr>`).join(''):'<tr><td class="empty-state" colspan="3">暂无状态变化</td></tr>';
}
async function probeSource(source,button){setLoading(button,true);try{const result=await api(`/source-health/${source}/probe`,{method:'POST'});toast(result.success?'来源可用':'来源检测失败',result.success?`${SOURCE_NAMES[source]} · ${Math.round(result.latency_ms||0)}ms · ${result.parsed_records} 条`:result.error,result.success?'success':'error');await loadSources();}catch(e){toast('检测失败',e.message,'error');}finally{setLoading(button,false);}}
async function probeAll(button){setLoading(button,true);try{const enabled=Object.entries((state.config||await api('/system/config')).sources).filter(([,cfg])=>cfg.enabled).map(([source])=>source);const results=[];for(const source of enabled)results.push(await api(`/source-health/${source}/probe`,{method:'POST'}));const ok=results.filter(x=>x.success).length;toast('可用性检测完成',`${ok}/${results.length} 个来源可用`,ok===results.length?'success':'info');await loadSources();}catch(e){toast('检测失败',e.message,'error');}finally{setLoading(button,false);}}
async function halfOpenSource(source,button){setLoading(button,true);try{await api(`/source-health/${source}/half-open`,{method:'POST'});toast('已进入半开状态','系统只会放行有限探测流量','success');await loadSources();}catch(e){toast('操作失败',e.message,'error');}finally{setLoading(button,false);}}
function openSourceControl(source){
  const row=state.sources.find(item=>item.source===source);if(!row)return;const form=$('#source-control-form');form.reset();form.elements.source.value=source;form.elements.base_rpm_limit.value=row.base_rpm_limit||4;form.elements.base_concurrency.value=row.base_concurrency||1;form.elements.failure_threshold.value=row.policy_json?.failure_threshold||3;form.elements.success_threshold.value=row.policy_json?.success_threshold||2;form.elements.max_cooldown_seconds.value=row.policy_json?.max_cooldown_seconds||86400;form.elements.cooldown_minutes.value=60;form.elements.cooldown_reason.value='管理员手动冷却';$('#source-control-title').textContent=`${SOURCE_NAMES[source]} · 访问策略`;$('#source-control-summary').innerHTML=[['当前状态',STATUS_NAMES[row.health_status]||row.health_status],['健康分',Math.round(row.health_score||0)],['当前速率',`${Number(row.current_rpm_limit||0).toFixed(1)} RPM`],['连续失败',row.consecutive_failures||0]].map(([l,v])=>`<div><span>${l}</span><strong>${escapeHtml(v)}</strong></div>`).join('');$('#source-control-modal').showModal();
}
async function submitSourceControl(event){if(isCancelDialogSubmit(event))return;event.preventDefault();const form=event.currentTarget,fd=new FormData(form),source=fd.get('source');const submitBtn=form.querySelector('[type="submit"]');setLoading(submitBtn,true);const body={base_rpm_limit:Number(fd.get('base_rpm_limit')),base_concurrency:Number(fd.get('base_concurrency')),failure_threshold:Number(fd.get('failure_threshold')),success_threshold:Number(fd.get('success_threshold')),max_cooldown_seconds:Number(fd.get('max_cooldown_seconds'))};try{await api(`/source-health/${source}/policy`,{method:'PATCH',body:JSON.stringify(body)});$('#source-control-modal').close();toast('访问策略已保存','','success');await loadSources();}catch(e){toast('保存失败',e.message,'error');}finally{setLoading(submitBtn,false);}}
async function startSourceCooldown(){const form=$('#source-control-form'),fd=new FormData(form),source=fd.get('source');try{await api(`/source-health/${source}/cooldown`,{method:'POST',body:JSON.stringify({minutes:Number(fd.get('cooldown_minutes')),reason:fd.get('cooldown_reason')||'管理员手动冷却'})});$('#source-control-modal').close();toast('来源已进入冷却','冷却期间任务会延迟，不会丢失','success');await loadSources();}catch(e){toast('操作失败',e.message,'error');}}
async function sourceModeAction(mode){const form=$('#source-control-form'),source=form.elements.source.value;try{if(mode==='half-open')await api(`/source-health/${source}/half-open`,{method:'POST'});else await api(`/source-health/${source}/mode/${mode}`,{method:'POST',body:JSON.stringify({reason:`管理员设置 ${mode}`})});$('#source-control-modal').close();toast('来源状态已更新','','success');await loadSources();}catch(e){toast('操作失败',e.message,'error');}}
async function crawlSource(source, button) {
  setLoading(button,true); try { const run = await api(`/crawl/${source}`,{method:'POST'}); if(run.status==='running'){ toast(`${SOURCE_NAMES[source]} 采集已启动`,'后台执行中，稍后刷新即可看到结果','success'); } else { toast(`${SOURCE_NAMES[source]} ${run.status==='skipped'?'未执行':'采集完成'}`, run.status==='skipped'?(run.message||'来源处于冷却或阻断状态'):`获取 ${run.fetched_count}，新增 ${run.new_count}，变化 ${run.changed_count}`, run.status==='succeeded'?'success':'info'); } await loadSources(); } catch(e){toast('采集失败',e.message,'error');} finally {setLoading(button,false);}
}
async function crawlAll(button) {
  setLoading(button,true); try { const enabled = Object.entries((state.config || await api('/system/config')).sources).filter(([,v])=>v.enabled).map(([k])=>k); const results=[]; for(const source of enabled) results.push(await api(`/crawl/${source}`,{method:'POST'})); toast('采集任务已全部提交', results.map(r=>`${SOURCE_NAMES[r.source]} ${r.status==='running'?'后台采集中':(r.status==='skipped'?(r.message||'未执行（来源正忙）'):(STATUS_NAMES[r.status]||r.status))}`).join(' · '),'success'); await loadPage(state.page); } catch(e){toast('采集失败',e.message,'error');} finally{setLoading(button,false);}
}

function historyPager(key, hasNext, limit=50) {
  const offset=state.historyOffsets[key];
  return `<button class="button subtle" data-action="history-page" data-history="${key}" data-step="-${limit}" ${offset===0?'disabled':''}>上一页</button><span>第 ${Math.floor(offset/limit)+1} 页</span><button class="button subtle" data-action="history-page" data-history="${key}" data-step="${limit}" ${!hasNext?'disabled':''}>下一页</button>`;
}
async function loadNotificationsPage() {
  const [notificationPage,notificationMetrics,channels,rules] = await Promise.all([api(`/notifications?limit=51&offset=${state.historyOffsets.notifications}&hidden_only=${$('#notifications-hidden').checked}`),api('/notifications?limit=300&include_hidden=true'),api('/channels'),api('/watch-rules')]);
  if (!notificationPage.length && state.historyOffsets.notifications) { state.historyOffsets.notifications=Math.max(0,state.historyOffsets.notifications-50); return loadNotificationsPage(); }
  const notifications=notificationPage.slice(0,50);
  Object.assign(state,{notifications,notificationMetrics,channels,rules}); renderNotificationMetrics(); renderChannels(); renderRules(); renderNotificationQueue(); $('#notifications-history-pages').innerHTML=historyPager('notifications',notificationPage.length>50);
  loadEmailReport();
}
async function loadEmailReport() {
  const [cfg,page] = await Promise.all([api('/email-report/settings'),api(`/email-report/logs?limit=51&offset=${state.historyOffsets.email}&hidden_only=${$('#email-report-hidden').checked}`)]);
  if (!page.length && state.historyOffsets.email) {state.historyOffsets.email=Math.max(0,state.historyOffsets.email-50); return loadEmailReport();}
  const logs=page.slice(0,50); Object.assign(state,{emailReport:cfg,emailReportLogs:logs}); renderEmailReport(); $('#email-history-pages').innerHTML=historyPager('email',page.length>50);
}
function renderEmailReport() {
  const cfg = state.emailReport; if (!cfg) return;
  // 定时刷新 / 发送历史分页 / 查看已隐藏 都会走到这里重渲染；用户有未保存编辑时跳过表单回填，
  // 避免静默回滚正在编辑的 SMTP 配置（约定同 api-log-retention 的 activeElement 防覆盖）。
  if (!state.emailReportFormDirty) {
    $('#email-report-enabled').checked = !!cfg.is_enabled;
    $('#email-report-smtp-host').value = cfg.smtp_host || '';
    $('#email-report-smtp-port').value = cfg.smtp_port || 465;
    $('#email-report-smtp-ssl').checked = !!cfg.smtp_use_ssl;
    $('#email-report-smtp-username').value = cfg.smtp_username || '';
    $('#email-report-smtp-password').value = '';
    $('#email-report-smtp-password').placeholder = cfg.smtp_password_masked ? `已配置：${cfg.smtp_password_masked}，留空不修改` : '客户端授权码';
    $('#email-report-sender').value = cfg.sender || '';
    $('#email-report-recipients').value = (cfg.recipients || []).join(', ');
    $('#email-report-interval').value = cfg.interval_hours || 48;
    $('#email-report-archive-days').value = cfg.archive_days || 30;
    $('#email-report-subject-prefix').value = cfg.subject_prefix || '';
  }
  const lines = [];
  if (cfg.last_report_at) lines.push(`上次发送：<strong>${formatDate(cfg.last_report_at)}</strong> · 新软件 <strong>${cfg.last_report_new_count}</strong> · 版本更新 <strong>${cfg.last_report_version_count}</strong> · 疑似下架 <strong>${cfg.last_report_disappeared_count}</strong>`);
  else lines.push('尚未发送过报表');
  if (cfg.is_enabled) lines.push(cfg.next_report_at ? `下次预计发送：<strong>${formatDate(cfg.next_report_at)}</strong>` : '启用后按汇总周期自动发送');
  else lines.push('当前未启用');
  if (cfg.last_report_status === 'failed') lines.push(`最近状态：<strong style="color:var(--orange)">失败</strong>（连续 ${cfg.consecutive_failures} 次）${cfg.last_report_error ? `：${escapeHtml(cfg.last_report_error)}` : ''}`);
  else if (cfg.last_report_status === 'sending') lines.push('最近状态：<strong>生成中…</strong>');
  else if (cfg.last_report_status === 'sent') lines.push(`最近状态：<strong style="color:var(--green)">成功</strong>${cfg.last_report_path ? ` · 留档 ${escapeHtml(cfg.last_report_path)}` : ''}`);
  $('#email-report-status').innerHTML = lines.join('<br>');
  $('#email-report-logs').innerHTML = (state.emailReportLogs||[]).length ? state.emailReportLogs.map(log=>`<tr><td>${formatDate(log.created_at)}</td><td>${statusBadge(log.status)}</td><td title="${escapeHtml(`${log.window_start} ~ ${log.window_end}`)}">${formatDate(log.window_start,false)} ~ ${formatDate(log.window_end,false)}</td><td>${log.new_count}</td><td>${log.version_count}</td><td>${log.major_count}</td><td>${log.disappeared_count}</td><td>${escapeHtml((log.recipients||[]).join(', ')||'—')}</td><td><span class="error-text" title="${escapeHtml(log.error||'')}">${escapeHtml(log.error||(log.storage_path?'已留档':'—'))}</span></td><td><button type="button" class="row-action admin-only" data-action="history-email" data-id="${escapeHtml(log.id)}" data-hidden="${!!log.hidden_at}">${log.hidden_at?'恢复':'隐藏'}</button></td></tr>`).join('') : '<tr><td class="empty-state" colspan="10">暂无发送记录</td></tr>';
  applyRoleVisibility();
}
async function saveEmailReport(event){
  const btn = event.currentTarget; setLoading(btn,true);
  const body = {
    is_enabled: $('#email-report-enabled').checked,
    smtp_host: $('#email-report-smtp-host').value.trim(),
    smtp_port: Number($('#email-report-smtp-port').value) || 465,
    smtp_use_ssl: $('#email-report-smtp-ssl').checked,
    smtp_username: $('#email-report-smtp-username').value.trim(),
    sender: $('#email-report-sender').value.trim(),
    recipients: String($('#email-report-recipients').value||'').split(/[,，;；\s]+/).map(s=>s.trim()).filter(Boolean),
    interval_hours: Number($('#email-report-interval').value) || 48,
    archive_days: Number($('#email-report-archive-days').value) || 30,
    subject_prefix: $('#email-report-subject-prefix').value.trim(),
  };
  const pwd = $('#email-report-smtp-password').value;
  if (pwd) body.smtp_password = pwd;
  try { await api('/email-report/settings',{method:'PATCH',body:JSON.stringify(body)}); toast('配置已保存','','success'); state.emailReportFormDirty=false; loadEmailReport(); }
  catch(e){ toast('保存失败',e.message,'error'); }
  finally { setLoading(btn,false); }
}
async function testEmailReport(event){
  const btn = event.currentTarget; setLoading(btn,true);
  try { const r = await api('/email-report/test',{method:'POST'}); if(r.status==='sent') toast('测试邮件已发送','','success'); else throw new Error(r.error||'发送失败'); }
  catch(e){ toast('测试失败',e.message,'error'); }
  finally { setLoading(btn,false); loadEmailReport(); }
}
async function sendEmailReportNow(event){
  const btn = event.currentTarget; setLoading(btn,true);
  try { const r = await api('/email-report/send-now',{method:'POST',body:JSON.stringify({})}); if(r.status==='sent') toast('报表已发送',`新软件 ${r.new_count} · 版本更新 ${r.version_count}`,'success'); else throw new Error(r.error||'发送失败'); }
  catch(e){ toast('发送失败',e.message,'error'); }
  finally { setLoading(btn,false); loadEmailReport(); }
}
function renderNotificationMetrics() {
  const counts = {pending:0,sending:0,retry:0,sent:0,dead:0}; state.notificationMetrics.forEach(n=>counts[n.status]=(counts[n.status]||0)+1);
  const delivered = counts.sent+counts.dead; const rate = delivered ? Math.round(counts.sent/delivered*1000)/10 : 100;
  $('#notification-metrics').innerHTML = [{l:'启用渠道',v:state.channels.filter(c=>c.is_enabled).length},{l:'订阅规则',v:state.rules.filter(r=>r.is_enabled).length},{l:'等待发送',v:counts.pending+counts.sending+counts.retry},{l:'发送成功率',v:`${rate}%`}].map(x=>`<div class="mini-metric"><span>${x.l}</span><strong>${x.v}</strong></div>`).join('');
}
function renderChannels() {
  $('#channels-grid').innerHTML = state.channels.length ? state.channels.map(channel=>{
    const hint = Object.values(channel.config_hint||{}).filter(v=>v!==false&&v!=='').join(' · ') || '配置已加密';
    return `<article class="card channel-card"><div class="channel-card-top"><span class="channel-type-icon ${channel.channel_type}">${channel.channel_type==='feishu'?'飞':channel.channel_type==='telegram'?'TG':channel.channel_type==='ntfy'?'N':'⌁'}</span>${statusBadge(channel.is_enabled?'active':'inactive')}</div><h3>${escapeHtml(channel.name)}</h3><p>${escapeHtml(CHANNEL_NAMES[channel.channel_type])}<br>${escapeHtml(hint)}${channel.created_by_api_key_id ? '<br>由开放 API 订阅管理' : ''}</p><div class="channel-meta"><small>${channel.last_test_at ? `测试 ${relativeTime(channel.last_test_at)} · ${STATUS_NAMES[channel.last_test_status] || channel.last_test_status || ''}` : '尚未测试'}</small><div class="channel-actions admin-only">${channel.created_by_api_key_id ? '' : `<button type="button" class="row-action" data-action="test-channel" data-id="${channel.id}" title="测试">✓</button><button type="button" class="row-action" data-action="edit-channel" data-id="${channel.id}" title="编辑或启停">编辑</button><button type="button" class="row-action" data-action="delete-channel" data-id="${channel.id}" title="删除">×</button>`}</div></div></article>`;
  }).join('') : `<div class="channel-empty"><div><strong>还没有通知渠道</strong><span>添加飞书、Telegram、ntfy 或 Webhook 后，匹配事件即可自动推送。</span></div></div>`;
  applyRoleVisibility();
}
function renderRules() {
  $('#rules-table').innerHTML = state.rules.length ? state.rules.map(rule=>`<tr><td><strong>${escapeHtml(rule.name)}</strong>${rule.created_by_api_key_id?'<small class="table-sub">由开放 API 订阅管理</small>':''}</td><td>${(rule.event_types||[]).map(eventBadge).join(' ') || '<span class="badge source">全部</span>'}</td><td>${(rule.sources||[]).map(sourceBadge).join(' ') || '<span class="badge source">全部</span>'}</td><td><span>${escapeHtml([...(rule.keywords||[]),...(rule.categories||[])].join('、') || '不限')}</span></td><td>${rule.channel_ids?.length ? `${rule.channel_ids.length} 个指定渠道` : '全部启用渠道'}</td><td>${statusBadge(rule.is_enabled?'active':'inactive')}</td><td>${rule.created_by_api_key_id?'<span class="data-note">请通过开放 API 管理</span>':`<div class="admin-only"><button type="button" class="row-action" data-action="edit-rule" data-id="${rule.id}">编辑</button><button type="button" class="row-action" data-action="delete-rule" data-id="${rule.id}">×</button></div>`}</td></tr>`).join('') : '<tr><td class="empty-state" colspan="7">暂无订阅规则</td></tr>';
  applyRoleVisibility();
}
function renderNotificationQueue() {
  $('#notifications-table').innerHTML = state.notifications.length ? state.notifications.map(row=>`<tr><td>${statusBadge(row.status)}</td><td>${escapeHtml(CHANNEL_NAMES[row.channel]||row.channel)}</td><td><div class="software-cell"><span class="software-icon">${escapeHtml(initials(row.payload_json?.name||row.payload_json?.source_name))}</span><div><strong>${escapeHtml(row.payload_json?.name||row.payload_json?.source_name||'测试消息')}</strong><small>${escapeHtml(row.payload_json?.source_name||'')}</small></div></div></td><td>${eventBadge(row.payload_json?.event_type||'store_metadata_changed')}</td><td>${row.attempt_count}</td><td>${formatDate(row.created_at)}</td><td><span class="error-text" title="${escapeHtml(row.last_error||'')}">${escapeHtml(row.last_error||'—')}</span></td><td>${row.can_retry && !row.is_hidden && ['dead','retry'].includes(row.status)?`<button type="button" class="row-action admin-only" data-action="retry-notification" data-id="${row.id}">↻</button>`:''}${row.is_hidden || ['sent','dead'].includes(row.status)?`<button type="button" class="row-action admin-only" data-action="history-notification" data-id="${escapeHtml(row.id)}" data-hidden="${!!row.is_hidden}">${row.is_hidden?'恢复':'隐藏'}</button>`:''}</td></tr>`).join('') : '<tr><td class="empty-state" colspan="8">暂无通知任务</td></tr>';
  applyRoleVisibility();
}

function channelFieldMarkup(type) {
  if (type==='feishu') return '<label>Webhook URL<input name="webhook_url" type="url" required placeholder="https://open.feishu.cn/open-apis/bot/v2/hook/..."></label><label>签名密钥（可选）<input name="secret" type="password" autocomplete="new-password"></label>';
  if (type==='telegram') return '<label>Bot Token<input name="bot_token" type="password" required autocomplete="new-password"></label><label>Chat ID<input name="chat_id" required placeholder="例如：-100123456789"></label>';
  if (type==='ntfy') return '<label>服务器地址<input name="server_url" type="url" value="https://ntfy.sh"></label><label>Topic<input name="topic" required></label><label>访问 Token（可选）<input name="token" type="password"></label><label>优先级<select name="priority"><option value="3">默认</option><option value="4">高</option><option value="5">紧急</option></select></label>';
  return '<label>Webhook URL<input name="url" type="url" required></label><label>Bearer Token（可选）<input name="bearer_token" type="password"></label><label>HMAC 签名密钥（推荐）<input name="signing_secret" type="password" autocomplete="new-password"></label><small>请求包含 X-Radar-Timestamp、X-Radar-Delivery 与 X-Radar-Signature，接收端应校验 5 分钟时钟窗口并去重。</small>';
}
function updateChannelFields() {
  const form = $('#channel-form');
  const replace = !form.dataset.id || $('#channel-replace').checked;
  $('#channel-fields').hidden = !replace;
  $('#channel-fields').innerHTML = replace ? channelFieldMarkup($('#channel-type').value) : '';
}
function openChannelModal(channel = null) {
  // A click event from the create button is not a channel.
  if (!channel?.id) channel = null;
  const form = $('#channel-form'); form.reset(); form.dataset.id = channel?.id || '';
  form.elements.name.value = channel?.name || '';
  form.elements.is_enabled.checked = channel?.is_enabled ?? true;
  $('#channel-type').value = channel?.channel_type || 'feishu';
  $('#channel-type').disabled = !!channel;
  $('#channel-replace-label').hidden = !channel;
  $('#channel-replace').checked = false;
  $('#channel-modal-title').textContent = channel ? '编辑通知渠道' : '新增通知渠道';
  updateChannelFields(); $('#channel-modal').showModal();
}
async function testChannel(id,button){setLoading(button,true);try{const result=await api(`/channels/${id}/test`,{method:'POST'}); if(result.status==='sent')toast('测试消息已发送','','success');else throw new Error(result.error||'发送失败');await loadNotificationsPage();}catch(e){toast('测试失败',e.message,'error');}finally{setLoading(button,false);}}
async function deleteChannel(id){const ok=await confirmDialog({title:'删除通知渠道',message:'删除后，依赖该渠道的订阅规则将无法投递；已排队的通知任务可能发送失败。',confirmText:'删除渠道',danger:true});if(!ok)return;try{await api(`/channels/${id}`,{method:'DELETE'});toast('渠道已删除','','success');loadNotificationsPage();}catch(e){toast('删除失败',e.message,'error');}}
function openRuleModal(rule=null){
  if(rule?.created_by_api_key_id){toast('由开放 API 订阅管理','请使用订阅接口管理该规则','info');return;}
  const form=$('#rule-form'); form.reset(); form.elements.id.value=rule?.id||''; form.elements.name.value=rule?.name||''; form.elements.is_enabled.checked=rule?.is_enabled??true;
  $$('input[name="event_types"]',form).forEach(input=>input.checked=rule ? rule.event_types.includes(input.value) : ['store_first_seen','store_version_changed','library_version_changed','review_pending'].includes(input.value));
  $$('input[name="sources"]',form).forEach(input=>input.checked=rule?.sources?.includes(input.value)||false);
  form.elements.keywords.value=(rule?.keywords||[]).join(', '); form.elements.categories.value=(rule?.categories||[]).join(', ');
  const channels=state.channels.filter(channel=>!channel.created_by_api_key_id);
  $('#rule-channel-options').innerHTML=channels.length?channels.map(c=>`<label><input type="checkbox" name="channel_ids" value="${c.id}" ${rule?.channel_ids?.includes(c.id)?'checked':''}> ${escapeHtml(c.name)}</label>`).join(''):'<small>请先添加通知渠道</small>';
  $('#rule-modal').showModal();
}
async function deleteRule(id){const ok=await confirmDialog({title:'删除订阅规则',message:'删除后，匹配该规则的事件将不再触发通知。',confirmText:'删除规则',danger:true});if(!ok)return;try{await api(`/watch-rules/${id}`,{method:'DELETE'});toast('规则已删除','','success');loadNotificationsPage();}catch(e){toast('删除失败',e.message,'error');}}

let auditOffset = 0;
const AUDIT_PAGE_SIZE = 100;
async function loadAudits() {
  let rows = await api(`/audit-logs?limit=${AUDIT_PAGE_SIZE + 1}&offset=${auditOffset}`);
  if (!rows.length && auditOffset) {
    auditOffset = Math.max(0, auditOffset - AUDIT_PAGE_SIZE);
    rows = await api(`/audit-logs?limit=${AUDIT_PAGE_SIZE + 1}&offset=${auditOffset}`);
  }
  state.audits = rows.slice(0, AUDIT_PAGE_SIZE);
  $('#audit-prev').disabled = auditOffset === 0;
  $('#audit-next').disabled = rows.length <= AUDIT_PAGE_SIZE;
  $('#audit-page').textContent = `第 ${Math.floor(auditOffset / AUDIT_PAGE_SIZE) + 1} 页`;
  renderAudits();
}
async function loadTeam() {
  const [team,apiKeys] = await Promise.all([api('/team'),api('/api-keys'),loadAudits()]);
  Object.assign(state,{team,apiKeys}); renderTeam(); renderApiKeys(); applyRoleVisibility();
}
function renderTeam(){ $('#team-table').innerHTML=state.team.map(user=>`<tr><td><div class="software-cell"><span class="avatar">${escapeHtml(initials(user.display_name))}</span><div><strong>${escapeHtml(user.display_name)}</strong><small>${escapeHtml(user.email)}</small></div></div></td><td><span class="badge source">${ROLE_NAMES[user.role]}</span></td><td>${statusBadge(user.is_active?'active':'inactive')}</td><td>${relativeTime(user.last_login_at)}</td><td>${formatDate(user.created_at,false)}</td><td>${state.me?.user.role==='owner' ? `<button type="button" class="row-action" data-action="edit-team-user" data-id="${escapeHtml(user.id)}">编辑</button>${user.id!==state.me.user.id ? `<button type="button" class="row-action" data-action="delete-team-user" data-id="${escapeHtml(user.id)}">删除</button>` : ''}` : '—'}</td></tr>`).join('')||'<tr><td class="empty-state" colspan="6">暂无成员</td></tr>'; }
function openUserModal(member = null) {
  const form = $('#user-form'); form.reset(); form.dataset.id = member?.id || '';
  const self = member?.id === state.me?.user.id;
  form.elements.display_name.value = member?.display_name || '';
  form.elements.email.value = member?.email || '';
  form.elements.email.readOnly = !!member;
  form.elements.role.value = member?.role || 'viewer'; form.elements.role.disabled = self;
  form.elements.password.required = !member; form.elements.password.disabled = self;
  form.elements.password.value = '';
  form.elements.is_active.checked = member?.is_active ?? true; form.elements.is_active.disabled = self;
  $('#user-active-label').hidden = !member;
  $('#user-password-label').textContent = self ? '修改自己的密码请使用账户设置' : member ? '重置密码（留空则不修改）' : '初始密码';
  $('#user-modal-title').textContent = member ? '编辑团队成员' : '添加团队成员';
  $('#user-modal').showModal();
}
async function deleteTeamUser(id) {
  const member = state.team.find(user => user.id === id);
  if (!member) return;
  const ok = await confirmDialog({title:'删除团队成员',message:`确定删除成员“${member.display_name}”？该账号将无法登录，其 API Key 将永久失效，关联订阅将停用，操作不可恢复。`,confirmText:'删除成员',danger:true});
  if (!ok) return;
  try { await api(`/team/${encodeURIComponent(id)}`,{method:'DELETE'}); await loadTeam(); toast('成员已删除','','success'); }
  catch(e) { toast('删除失败',e.message,'error'); }
}
async function deleteAuditLog(id) {
  const ok = await confirmDialog({title:'删除审计日志',message:'该条日志将被永久删除，并留下一条删除操作记录。',confirmText:'删除日志',danger:true});
  if (!ok) return;
  try { await api(`/audit-logs/${encodeURIComponent(id)}`,{method:'DELETE'}); await loadTeam(); toast('日志已删除','','success'); }
  catch(e) { toast('删除失败',e.message,'error'); }
}
async function cleanupAuditLogs() {
  const button = $('#audit-cleanup');
  const days = Number($('#audit-cleanup-age').value);
  let deleted = 0;
  setLoading(button, true);
  try {
    const preview = await api('/audit-logs/cleanup',{method:'POST',body:JSON.stringify({older_than_days:days,dry_run:true})});
    if (!preview.matched) { toast('没有符合条件的审计日志','','info'); return; }
    const ok = await confirmDialog({title:'清理审计日志',message:`将永久删除本工作区截至 ${formatDate(preview.cutoff)} 的 ${preview.matched} 条审计日志，操作会留下一条清理记录。`,confirmText:'确认清理',danger:true});
    if (!ok) return;
    let remaining = preview.matched, operationId = null;
    while (remaining > 0) {
      const result = await api('/audit-logs/cleanup',{method:'POST',body:JSON.stringify({older_than_days:days,dry_run:false,cutoff:preview.cutoff,operation_id:operationId})});
      deleted += result.deleted;
      remaining = result.remaining;
      operationId = result.operation_id;
      button.textContent = `已清理 ${deleted} 条`;
      if (!result.deleted && remaining) throw new Error('仍有日志正在处理，请稍后重试');
    }
    auditOffset = 0;
    await loadAudits();
    toast(`已清理 ${deleted} 条审计日志`,'','success');
  } catch(e) {
    toast('清理未完成',`已确认清理 ${deleted} 条；${e.message}。请刷新查看后重试。`,'error');
    if (deleted) { auditOffset = 0; await loadAudits().catch(()=>{}); }
  }
  finally { setLoading(button,false); }
}
function renderApiKeys(){ $('#api-key-list').innerHTML=state.apiKeys.length?state.apiKeys.map(key=>{const badge=apiKeyScopeBadge(key.scopes);return `<div class="api-key-item"><div><strong>${escapeHtml(key.name)}</strong> ${badge}<small>${escapeHtml(key.prefix)}… · ${key.last_used_at?'最近使用 '+relativeTime(key.last_used_at):'从未使用'}</small></div><button type="button" class="row-action" data-action="revoke-key" data-id="${key.id}" title="吊销">×</button></div>`;}).join(''):'<div class="empty-state">暂无 API Key</div>'; }
// 审计详情 JSON 可能含 64 位 sha256 等不可断 token，直接塞进 td 会把表格撑到
// 卡片右缘裁掉同行「删除」按钮；截断 120 字符补省略号，悬停经 title 看全文，
// 宽度与截断由 .audit-detail（同 .task-message 约束）负责。
function auditDetailCell(log){
  const json=JSON.stringify(log.metadata_json||{});
  const text=json.length>120?json.slice(0,120)+'…':json;
  return `<span class="audit-detail" title="${escapeHtml(json)}">${escapeHtml(text)}</span>`;
}
function renderAudits(){ $('#audit-table').innerHTML=state.audits.length?state.audits.map(log=>`<tr><td>${formatDate(log.created_at)}</td><td><code>${escapeHtml(log.action)}</code></td><td>${escapeHtml([log.resource_type,log.resource_id].filter(Boolean).join(' · ')||'—')}</td><td>${escapeHtml(log.ip_address||'—')}</td><td>${auditDetailCell(log)}</td><td>${state.me?.user.role==='owner' ? `<button type="button" class="row-action" data-action="delete-audit-log" data-id="${escapeHtml(log.id)}">删除</button>` : '—'}</td></tr>`).join(''):'<tr><td class="empty-state" colspan="6">暂无审计记录</td></tr>'; }
async function revokeApiKey(id){const ok=await confirmDialog({title:'吊销 API Key',message:'吊销后，使用该 Key 的脚本与外部系统将立即无法调用接口。',confirmText:'立即吊销',danger:true});if(!ok)return;try{await api(`/api-keys/${id}`,{method:'DELETE'});toast('API Key 已吊销','','success');loadPage(state.page);}catch(e){toast('操作失败',e.message,'error');}}
async function enableApiKey(id){try{await api(`/api-keys/${id}/enable`,{method:'POST'});toast('API Key 已重新启用','因角色晋升作废的密钥需轮换后使用','success');loadPage(state.page);}catch(e){toast('操作失败',e.message,'error');}}

/* ===== 开放 API 管控（Key / 配额 / 调用日志） ===== */
let apiConsoleSequence = 0;
async function loadApiConsole(){
  renderApiExample();
  loadBusinessCapabilities().catch(e=>{ $('#api-business-meta').textContent=e.message; });
  const sequence = ++apiConsoleSequence;
  const [usage, logs, overview] = await Promise.all([
    api('/api-keys/usage'),
    api(`/api-request-logs?${apiLogParams()}`),
    api('/api-governance/overview'),
  ]);
  if(sequence !== apiConsoleSequence) return;
  state.apiGovernance = overview;
  if(!overview.can_view_anonymous_logs && $('#apilogs-key').value==='anonymous') $('#apilogs-key').value='';
  renderApiGovernance(overview);
  state.apiKeyUsage = usage; state.apiLogs = logs;
  renderApiConsoleMetrics(usage);
  renderApiKeyUsage(usage);
  renderApiLogs(logs);
}
function renderApiExample(){
  const task=$('#api-example-task').value, source=$('#api-example-source').value;
  const language=$('#api-example-language').value;
  const business=task.startsWith('business-');
  const yybDiscovery=task==='yingyongbao-discoveries';
  $('#api-example-source').disabled=task==='current'||business||yybDiscovery;
  const path=yybDiscovery?'yingyongbao/discoveries':business?(task==='business-library'?'business/library/items':'business/tasks'):task==='current'?'targeted/software':task==='targeted'?'targeted/updates':'events';
  const params=new URLSearchParams({limit:'500'});
  if(yybDiscovery){params.set('format','events');params.set('cursor','start');}
  else if(task==='current'||business)params.set('offset','0');
  else {
    if(task==='changes'){
      params.append('event_types','store_first_seen');
      params.append('event_types','store_version_changed');
    }else params.set('event_type',task==='discoveries'?'store_first_seen':'store_version_changed');
    params.set('cursor','start');
    if(source!=='all')params.set('source',source);
  }
  const url=new URL(appUrl(`/api/v1/open/${path}`),location.origin);
  url.search=params.toString();
  $('#api-example-code').textContent=language==='powershell'
    ? `# 首次运行：$env:RADAR_API_KEY = Read-Host 'API Key'\n$headers = @{ 'X-API-Key' = $env:RADAR_API_KEY }\n$result = Invoke-RestMethod '${url.href}' -Headers $headers\n$result | ConvertTo-Json -Depth 12`
    : `# 先从环境变量设置 RADAR_API_KEY\ncurl --fail-with-body '${url.href}' \\\n  -H "X-API-Key: $RADAR_API_KEY"`;
}
let businessCapabilities=null;
async function loadBusinessCapabilities(){
  if(!businessCapabilities){
    const response=await fetch(appUrl('/static/api-business-manifest.json'),{cache:'no-cache'});
    if(!response.ok)throw new Error('业务能力清单暂不可用');
    businessCapabilities=await response.json();
  }
  renderBusinessCapabilities();
}
function renderBusinessCapabilities(){
  if(!businessCapabilities)return;
  const query=$('#api-business-search').value.trim().toLowerCase();
  const rows=businessCapabilities.filter(r=>[r.group,r.group_name||'',r.path,r.method,r.scope,r.name].join(' ').toLowerCase().includes(query));
  $('#api-business-meta').textContent=`共 ${businessCapabilities.length} 项业务操作 · 当前显示 ${rows.length} 项 · 实际权限同时取决于 Key scope、创建者角色与工作区`;
  $('#api-business-table').innerHTML=rows.length?rows.map(r=>`<tr><td>${escapeHtml(r.group_name||r.group)}</td><td><strong>${escapeHtml(r.method)}</strong></td><td><code>${escapeHtml(appUrl(r.path))}</code></td><td>${apiKeyScopeBadge([r.scope])}</td></tr>`).join(''):'<tr><td colspan="4">没有匹配的接口</td></tr>';
}
$('#api-business-search').addEventListener('input',renderBusinessCapabilities);
['#api-example-task','#api-example-source','#api-example-language'].forEach(selector=>$(selector).addEventListener('change',renderApiExample));
$('#api-example-copy').addEventListener('click',async()=>{try{await navigator.clipboard.writeText($('#api-example-code').textContent);toast('已复制调用示例','','success');}catch(e){toast('复制失败',e.message,'error');}});
function apiLogParams(){
  const params = new URLSearchParams({limit:String(state.apiLogsLimit), offset:String(state.apiLogsOffset)});
  const key = $('#apilogs-key').value; const status = $('#apilogs-status').value; const path = $('#apilogs-path').value.trim();
  if (key) params.set('api_key_id', key);
  if (status) params.set('status_class', status);
  if (path) params.set('path', path);
  const hours = $('#apilogs-window').value;
  $('#apilogs-custom-since').hidden=hours!=='custom';
  $('#apilogs-custom-until').hidden=hours!=='custom';
  if(hours && hours !== 'custom') params.set('since', new Date(Date.now()-Number(hours)*3600000).toISOString());
  if(hours === 'custom') {
    const since=$('#apilogs-since').value, until=$('#apilogs-until').value;
    if(since) params.set('since',new Date(since).toISOString());
    if(until) params.set('until',new Date(until).toISOString());
  }
  const statusCode=$('#apilogs-exact-status').value, slow=$('#apilogs-slow').value, requestId=$('#apilogs-request-id').value.trim();
  if(statusCode) params.set('status_code',statusCode);
  if(slow) params.set('min_duration_ms',slow);
  if(requestId) params.set('request_id',requestId);
  return params;
}
function renderApiConsoleMetrics(rows){
  const now = Date.now();
  const activeCount = rows.filter(r => r.is_active && !(r.expires_at && parseInstant(r.expires_at).getTime() < now)).length;
  const items = [
    {l:'活跃 Key', v:`${activeCount} / ${rows.length}`},
    {l:'本小时调用', v:compactNumber(rows.reduce((s,r)=>s+r.requests_this_hour,0))},
    {l:'24 小时调用', v:compactNumber(rows.reduce((s,r)=>s+r.requests_24h,0))},
    {l:'活跃 Webhook 订阅', v:rows.reduce((s,r)=>s+r.active_subscriptions,0)},
  ];
  $('#apiconsole-metrics').innerHTML = items.map(x=>`<div class="mini-metric"><span>${x.l}</span><strong>${x.v}</strong></div>`).join('');
}
function apiKeyScopeBadge(scopes){
  const list = scopes || ['full'];
  if(list.includes('full'))return '<span class="badge source" title="完整管理权限">完全访问</span>';
  for(const [scope,label] of [['operations:manage','运行管理'],['business:write','业务读写'],['business:read','业务只读']]){
    if(list.includes(scope))return `<span class="badge source" title="${scope}">${label}</span>`;
  }
  if (list.includes('catalog:webhook')) return '<span class="badge source" title="开放数据 API + 自有 Webhook 订阅">目录+Webhook</span>';
  return '<span class="badge source" title="只能调用 /api/v1/open 开放数据接口">只读目录</span>';
}
function renderApiKeyUsage(rows){
  const now = Date.now();
  $('#apiusage-table').innerHTML = rows.length ? rows.map(row=>{
    const expired = !!(row.expires_at && parseInstant(row.expires_at).getTime() < now);
    const expiring=!!(row.is_active && row.expires_at && !expired && parseInstant(row.expires_at).getTime()-now<=7*86400000);
    const status = expired ? '<span class="badge dead" title="已过有效期，调用会返回 401">已过期</span>' : expiring ? '<span class="badge pending" title="将在 7 天内到期，请及时续期或轮换">即将到期</span>' : statusBadge(row.is_active?'active':'inactive');
    const ratePct = row.rate_limit_per_hour > 0 ? Math.min(100, Math.round(row.requests_this_hour / row.rate_limit_per_hour * 100)) : 0;
    const subPct = row.subscription_limit > 0 ? Math.min(100, Math.round(row.active_subscriptions / row.subscription_limit * 100)) : 0;
    const rateTone = ratePct >= 90 ? 'error-text' : ratePct >= 70 ? '' : '';
    const canManage = row.can_manage === true;
    const actions = row.is_active
      ? `<button type="button" class="row-action" data-action="revoke-key" data-id="${row.id}" title="吊销">×</button>`
      : row.can_enable === true ? `<button type="button" class="row-action" data-action="enable-key" data-id="${row.id}" title="重新启用">↻</button>` : '';
    const restricted = !canManage ? '<small class="table-sub">仅所有者可编辑或启用</small>' : !row.is_active && row.can_enable !== true ? '<small class="table-sub">无法启用：请检查有效期及创建者状态</small>' : '';
    return `<tr><td><strong>${escapeHtml(row.name)}</strong><small class="table-sub">${escapeHtml(row.prefix)}…</small>${row.description?`<small class="table-sub">${escapeHtml(row.description)}</small>`:''}${restricted}</td><td>${apiKeyScopeBadge(row.scopes)}</td><td>${status}</td><td><div class="usage-cell"><strong class="${rateTone}">${compactNumber(row.requests_this_hour)} / ${row.rate_limit_per_hour>0?compactNumber(row.rate_limit_per_hour):'不限'}</strong><div class="progress"><span style="width:${ratePct}%"></span></div></div></td><td>${compactNumber(row.requests_24h)}</td><td><div class="usage-cell"><strong>${row.active_subscriptions} / ${row.subscription_limit}</strong><div class="progress"><span style="width:${subPct}%"></span></div></div></td><td>${relativeTime(row.last_used_at)}</td><td>${row.expires_at ? formatDate(row.expires_at,false) : '永不过期'}</td><td><button type="button" class="row-action" data-action="logs-for-key" data-id="${row.id}" title="查看该 Key 的调用日志">≡</button>${canManage?`<button type="button" class="row-action" data-action="edit-api-key" data-id="${row.id}" title="编辑名称、权限、有效期与配额">✎</button>`:''}${canManage&&row.is_active&&!expired?`<button type="button" class="row-action" data-action="rotate-api-key" data-id="${row.id}" title="轮换密钥">⟳</button>`:''}${actions}</td></tr>`;
  }).join('') : '<tr><td colspan="9" class="empty-state">还没有 API Key — 点击右上角「创建 API Key」签发第一把</td></tr>';
  applyRoleVisibility();
}
function renderApiLogs(page){
  state.apiLogsTotal = page.total;
  const keySelect = $('#apilogs-key'); const selectedKey = keySelect.value;
  keySelect.innerHTML = '<option value="">全部 Key</option>' + (state.apiGovernance?.can_view_anonymous_logs?'<option value="anonymous">匿名 / 未授权</option>':'') + state.apiKeyUsage.map(k=>`<option value="${k.id}">${escapeHtml(k.name)}（${escapeHtml(k.prefix)}…）</option>`).join('');
  keySelect.value = selectedKey;
  $('#apilogs-meta').textContent = `共 ${compactNumber(page.total)} 条调用记录`;
  const current = Math.floor(state.apiLogsOffset / state.apiLogsLimit) + 1;
  $('#apilogs-page').textContent = `第 ${current} 页`;
  $('#apilogs-prev').disabled = state.apiLogsOffset === 0;
  $('#apilogs-next').disabled = state.apiLogsOffset + state.apiLogsLimit >= page.total;
  $('#apilogs-table').innerHTML = page.items.length ? page.items.map(row=>{
    const cls = row.status_code >= 500 ? 'failed' : row.status_code >= 400 ? 'pending' : 'succeeded';
    const keyCell = row.key_name
      ? `<strong>${escapeHtml(row.key_name)}</strong><small class="table-sub">${escapeHtml(row.key_prefix)}…</small>`
      : '<span class="badge meta" title="未携带或携带无效 Key 的请求">匿名</span>';
    const shown = row.path.length > 56 ? `${row.path.slice(0,56)}…` : row.path;
    return `<tr><td title="${escapeHtml(row.created_at)}">${formatDate(row.created_at)}</td><td>${keyCell}</td><td><code>${escapeHtml(row.method)}</code></td><td><code title="${escapeHtml(row.path)}">${escapeHtml(shown)}</code></td><td><span class="badge ${cls}">${row.status_code}</span></td><td>${formatLatency(row.duration_ms)}</td><td>${escapeHtml(row.client_ip || '—')}<small class="table-sub" title="${escapeHtml(row.request_id||'')}">${escapeHtml(row.request_id||'—')}</small></td><td><button type="button" class="row-action" data-api-log-id="${escapeHtml(row.id)}">删除</button></td></tr>`;
  }).join('') : '<tr><td colspan="8" class="empty-state">暂无匹配的调用记录</td></tr>';
}
async function manualCleanupApiLogs(logId = null) {
  const button = $('#apilogs-clear-filtered');
  if (button.disabled) return;
  const params = logId ? {log_id:logId} : Object.fromEntries(apiLogParams());
  delete params.limit; delete params.offset;
  let deleted = 0;
  setLoading(button,true);
  try {
    const preview = await api('/api-governance/logs/manual-cleanup',{method:'POST',body:JSON.stringify({...params,dry_run:true})});
    if (!preview.matched) { toast('没有可清理的日志','','info'); return; }
    const scope = preview.includes_anonymous ? '包含可见的匿名请求。' : '';
    const ok = await confirmDialog({title:logId?'删除调用日志':'清理筛选结果',message:`匹配 ${preview.matched} 条，将分批清理。${scope}删除后不可恢复，配额和操作审计不受影响。`,confirmText:logId?'删除日志':'清理日志',danger:true});
    if (!ok) return;
    let remaining = preview.matched;
    while (remaining > 0 && deleted < preview.matched) {
      const maxRows = Math.min(preview.batch_size, preview.matched-deleted);
      const result = await api('/api-governance/logs/manual-cleanup',{method:'POST',body:JSON.stringify({...params,snapshot_at:preview.snapshot_at,dry_run:false,max_rows:maxRows})});
      deleted += result.deleted; remaining = result.remaining;
      button.textContent = `正在清理 ${deleted} / ${preview.matched}`;
      if (!result.deleted) break;
    }
    toast(`已清理 ${deleted} 条日志`,remaining?`还有 ${remaining} 条匹配记录，可继续清理`: '已完成本次清理','success');
    state.apiLogsOffset=0; await loadApiConsole();
  } catch(e) { toast('清理未完成',`${deleted ? `已清理 ${deleted} 条；` : ''}${e.message}`,'error'); if(deleted) { state.apiLogsOffset=0; await loadApiConsole().catch(()=>{}); } }
  finally { setLoading(button,false); }
}
function filterLogsForKey(id){
  // 该按钮只出现在管控页用量表格里，页面必已加载、Key 下拉必有该选项。
  state.apiLogsOffset = 0;
  $('#apilogs-key').value = id;
  loadApiConsole().catch(e=>toast('加载失败',e.message,'error'));
  $('#apilogs-key').closest('.card').scrollIntoView({behavior:'smooth'});
}

async function loadSettings() { const canAdmin=['owner','admin'].includes(state.me?.user?.role); const [config,stats,runtime,channels]=await Promise.all([api('/system/config'),api('/dashboard/stats'),canAdmin?api('/system/runtime-health'):Promise.resolve({instances:[],healthy_instance_count:0,stale_instance_count:0}),api('/channels').catch(()=>state.channels)]); Object.assign(state,{config,stats,runtime,channels}); renderSettings(); }
function renderSettings(){
  const {user,workspace}=state.me;
  $('#workspace-settings').innerHTML=[['工作区',workspace.name],['标识',workspace.slug],['部署模式','自托管 · 免费'],['当前账号',user.email],['账号角色',ROLE_NAMES[user.role]]].map(([a,b])=>`<div><dt>${a}</dt><dd>${escapeHtml(b)}</dd></div>`).join('');
  $('#system-settings').innerHTML=[['应用版本',state.config.version],['运行环境',state.config.environment],['软件实体',compactNumber(state.stats.total_software)],['任务架构',state.config.architecture?.mode||'分布式'],['消息总线',state.config.architecture?.message_bus||'NATS JetStream'],['通知 Worker',state.config.notifications_enabled?'已启用':'已关闭'],['环境通知',state.config.environment_channels.join('、')||'未配置']].map(([a,b])=>`<div><dt>${a}</dt><dd>${escapeHtml(b)}</dd></div>`).join('');
  const instances=state.runtime?.instances||[]; $('#service-health-list').innerHTML=instances.length?instances.map(row=>`<div class="readiness-item"><span class="readiness-icon ${row.healthy?'ok':'warn'}">${row.healthy?'✓':'!'}</span><div><strong>${escapeHtml(row.service_name)}</strong><small>${escapeHtml(row.lane)} · ${escapeHtml(row.hostname)}:${row.process_id} · ${relativeTime(row.last_seen_at)}</small></div><span class="badge ${row.healthy?'succeeded':'failed'}">${row.healthy?'健康':'过期'}</span></div>`).join(''):'<div class="empty-state">Viewer 无权查看，或尚未收到服务心跳</div>';
  const checks=[
    {ok:!state.config.warnings.some(w=>w.includes('APP_SECRET_KEY')),title:'应用密钥',desc:'使用至少 32 字符的随机 APP_SECRET_KEY'},
    {ok:!state.config.warnings.some(w=>w.includes('BOOTSTRAP_ADMIN_PASSWORD')),title:'管理员密码',desc:'已替换首次部署默认密码'},
    {ok:state.config.environment!=='production'||!state.config.warnings.some(w=>w.includes('COOKIE_SECURE')),title:'HTTPS Cookie',desc:'生产环境启用 COOKIE_SECURE'},
    {ok:state.channels?.length>0||state.config.environment_channels.length>0,title:'通知渠道',desc:'至少配置一个可用通知目标'},
    {ok:state.stats.active_sources>0,title:'数据源采集',desc:'至少一个来源最近成功采集'},
    {ok:state.stats.source_total>0,title:'数据持久化',desc:'PostgreSQL / SQLite 连接正常'}
  ];
  $('#readiness-list').innerHTML=checks.map(c=>`<div class="readiness-item"><span class="readiness-icon ${c.ok?'ok':'warn'}">${c.ok?'✓':'!'}</span><div><strong>${c.title}</strong><small>${c.desc}</small></div><span class="badge ${c.ok?'succeeded':'pending'}">${c.ok?'已通过':'待处理'}</span></div>`).join('');
  loadHeatSettings().catch(() => {});
}

function setDetailDrawer(open){
  const drawer = $('#detail-drawer');
  drawer.classList.toggle('is-open', open);
  if (!open && document.activeElement && drawer.contains(document.activeElement)) {
    // Release focus before hiding: Chrome blocks aria-hidden on an ancestor
    // of the focused element (inert's focus eviction is async, so the
    // synchronous aria-hidden assignment below would otherwise be rejected).
    document.activeElement.blur();
  }
  // inert both blocks focus and removes the subtree from the a11y tree, which
  // aria-hidden alone cannot do while a descendant still holds focus.
  drawer.inert = !open;
  drawer.setAttribute('aria-hidden', String(!open));
}

function openDetail(item,event=null){
  $('#drawer-title').textContent=item.name; const currentVersion=item.version_claimed||'未知'; const changeLine=event?.event_type==='store_version_changed'?`${escapeHtml(event.old_version||'首次收录')} → ${escapeHtml(event.new_version||'未知')}`:'';
  $('#drawer-body').innerHTML=`<div class="detail-hero">${softwareIcon(item)}<div><strong>${escapeHtml(item.name)}</strong><small>${escapeHtml(item.publisher_claimed||'开发商未知')}</small></div></div><div class="detail-grid"><div class="detail-stat"><span>当前版本</span><strong>${escapeHtml(currentVersion)}</strong></div><div class="detail-stat"><span>来源</span><strong>${escapeHtml(SOURCE_NAMES[item.source]||item.source)}</strong></div><div class="detail-stat"><span>分类</span><strong>${escapeHtml(categoryDisplay(item))}</strong></div><div class="detail-stat"><span>商店 ID</span><strong>${escapeHtml(item.store_item_id)}</strong></div><div class="detail-stat"><span>首次发现</span><strong>${formatDate(item.first_seen_at)}</strong></div><div class="detail-stat"><span>最近见到</span><strong>${formatDate(item.last_seen_at)}</strong></div></div>${event?`<div class="detail-section"><h3>本次变化</h3><p>${changeLine?`版本变化：${changeLine}\n`:''}${escapeHtml(EVENT_NAMES[event.event_type])}\n变化字段：${escapeHtml((event.changed_fields||[]).join('、')||'—')}\n检测时间：${formatDate(event.created_at)}</p></div>`:''}<div class="detail-section"><h3>软件描述</h3><p>${escapeHtml(item.description||'当前来源未提供软件描述。')}</p></div><div class="detail-section"><h3>可追溯证据</h3>${item.detail_url?`<a class="evidence-link" href="${safeExternalUrl(item.detail_url)}" target="_blank" rel="noopener noreferrer"><span>打开原始商店页面</span><strong>↗</strong></a>`:(item.detail_url_state==='dead'?'<p>该条目详情页已失效（可能已下架），原始采集快照仍保存在证据仓库。</p>':'<p>该条目为商店推荐位占位条目，无公开详情页，原始采集快照仍保存在证据仓库。</p>')}</div>`;
  setDetailDrawer(true);
}
function closeDetail(){ setDetailDrawer(false); }

function applyRoleVisibility(){ if(!state.me)return; const role=state.me.user.role; $$('.admin-only').forEach(el=>el.hidden=!['owner','admin'].includes(role)); $$('.owner-only').forEach(el=>el.hidden=role!=='owner'); }

let searchSeq = 0;
async function globalSearch(query){
  const box=$('#search-results'); if(query.trim().length<2){box.hidden=true;return;}
  const seq=++searchSeq;
  try{const rows=await api(`/listings?q=${encodeURIComponent(query.trim())}&limit=8`); if(seq!==searchSeq)return; box.innerHTML=rows.length?rows.map((item,index)=>`<button class="search-result" data-index="${index}">${softwareIcon(item)}<span><strong>${escapeHtml(item.name)}</strong><small>${escapeHtml(item.publisher_claimed||SOURCE_NAMES[item.source]||item.source)} · ${escapeHtml(item.version_claimed||'版本未知')}</small></span></button>`).join(''):'<div class="empty-state">没有找到软件</div>'; box.hidden=false; $$('.search-result',box).forEach(btn=>btn.addEventListener('click',()=>{openDetail(rows[Number(btn.dataset.index)]);box.hidden=true;}));}catch(e){box.hidden=true;}
}


function listFrom(value){ return String(value||'').split(/[,，;；]/).map(s=>s.trim()).filter(Boolean); }
function confidenceBadge(value){ const n=Number(value||0); const label=n>=.85?'高可信':n>=.65?'可信':n>=.45?'待确认':'证据不足'; const cls=n>=.85?'succeeded':n>=.65?'active':n>=.45?'pending':'error'; return `<span class="badge ${cls}" title="${Math.round(n*100)}%">${label} ${Math.round(n*100)}%</span>`; }
function sourceTypeName(value){ return ({auto:'自动识别',catalog:'现有目录',github:'GitHub Releases',winget:'WinGet',appcast:'Appcast',json:'JSON 更新端点',html:'HTML',manual:'手工维护'})[value]||value; }

async function loadLibrary(){
  // 多取 1 条探测是否还有下一页：limit 恰好整页时 `length<limit` 无法区分满页与末页。
  const params=new URLSearchParams({limit:String(state.libraryLimit+1),offset:String(state.libraryOffset)}); const q=$('#library-query').value.trim(), status=$('#library-status').value, enabled=$('#library-enabled').value;
  if(q)params.set('q',q); if(status)params.set('status',status); if(enabled)params.set('enabled',enabled);
  const [stats,fetched]=await Promise.all([api('/library/stats'),api(`/library/items?${params}`)]); let items=fetched;
  // 过滤条件变化后落在空页时回退一页（同 loadTasks/loadImports 的处理）。
  if(!items.length&&state.libraryOffset){state.libraryOffset=Math.max(0,state.libraryOffset-state.libraryLimit);params.set('offset',String(state.libraryOffset));items=await api(`/library/items?${params}`);}
  state.libraryHasMore=items.length>state.libraryLimit; state.libraryStats=stats; state.library=items.slice(0,state.libraryLimit); renderLibrary();
}
function renderLibrary(){
  const s=state.libraryStats||{}; $('#library-metrics').innerHTML=[{l:'监控软件',v:s.total||0},{l:'已启用',v:s.enabled||0},{l:'高可信版本',v:s.verified_versions||0},{l:'异常待处理',v:s.errors||0}].map(x=>`<div class="mini-metric"><span>${x.l}</span><strong>${compactNumber(x.v)}</strong></div>`).join('');
  $('#library-meta').textContent=state.library.length?`显示第 ${state.libraryOffset+1}–${state.libraryOffset+state.library.length} 个监控条目`:'没有匹配的监控条目'; $('#library-page').textContent=`第 ${Math.floor(state.libraryOffset/state.libraryLimit)+1} 页`; $('#library-prev').disabled=state.libraryOffset===0; $('#library-next').disabled=!state.libraryHasMore;
  $('#library-table').innerHTML=state.library.length?state.library.map((item,index)=>`<tr data-library-index="${index}"><td><div class="software-cell"><span class="software-icon">${escapeHtml(initials(item.name))}</span><div><strong>${escapeHtml(item.name)}</strong><small>${escapeHtml(item.publisher||item.tags?.join(' · ')||'发布者未知')}</small></div></div></td><td><strong>${escapeHtml(item.current_version||'等待基线')}</strong>${item.pending_review?'<span class="badge pending">待复核</span>':''}<small class="table-sub">${item.evidence_count||0} 条证据</small></td><td><span class="badge source">${escapeHtml(sourceTypeName(item.source_type))}</span></td><td>${confidenceBadge(item.confidence)}</td><td>${item.check_interval_minutes} 分钟</td><td title="${escapeHtml(item.next_check_at||'')}">${relativeTime(item.next_check_at)}</td><td>${statusBadge(item.status)}</td><td><div class="row-actions"><button type="button" class="row-action admin-only" data-action="library-check" data-id="${item.id}" title="立即检查">↻</button><button type="button" class="row-action admin-only" data-action="library-edit" data-id="${item.id}" title="编辑">✎</button><button type="button" class="row-action admin-only" data-action="library-delete" data-id="${item.id}" title="删除">×</button></div></td></tr>`).join(''):'<tr><td class="empty-state" colspan="8">监控库为空，可手动添加或从 Excel 导入</td></tr>';
  applyRoleVisibility();
  $$('tr[data-library-index]', $('#library-table')).forEach(row=>{row.classList.add('clickable');row.addEventListener('click',e=>{if(e.target.closest('button'))return;openLibraryDetail(state.library[Number(row.dataset.libraryIndex)]);});});
}
async function openLibraryDetail(item){
  const drawer=$('#detail-drawer'); drawer.dataset.loadingId=item.id;
  $('#drawer-title').textContent=item.name; $('#drawer-body').innerHTML='<div class="skeleton-list"></div>'; setDetailDrawer(true);
  try{const data=await api(`/library/items/${item.id}/history?limit=30`); if(drawer.dataset.loadingId!==item.id)return; const selected=data.observations.filter(x=>x.is_selected).slice(0,10); const checks=data.checks.slice(0,12); const updates=data.updates||[]; $('#drawer-body').innerHTML=`<div class="detail-hero"><span class="software-icon">${escapeHtml(initials(item.name))}</span><div><strong>${escapeHtml(item.name)}</strong><small>${escapeHtml(item.publisher||'发布者未知')}</small></div></div><div class="detail-grid"><div class="detail-stat"><span>当前版本</span><strong>${escapeHtml(item.current_version||'等待基线')}</strong>${item.pending_review?'<small class="table-sub" style="color:var(--orange)">更新待人工复核</small>':''}</div><div class="detail-stat"><span>可信度</span><strong>${Math.round((item.confidence||0)*100)}%</strong></div><div class="detail-stat"><span>来源</span><strong>${escapeHtml(sourceTypeName(item.source_type))}</strong></div><div class="detail-stat"><span>证据数量</span><strong>${item.evidence_count||0}</strong></div><div class="detail-stat"><span>最近成功</span><strong>${relativeTime(item.last_success_at)}</strong></div><div class="detail-stat"><span>下次检查</span><strong>${relativeTime(item.next_check_at)}</strong></div></div><div class="detail-section"><h3>选中证据</h3>${selected.length?selected.map(obs=>`<a class="evidence-link" href="${safeExternalUrl(obs.source_url||'#')}" ${obs.source_url?'target="_blank" rel="noopener noreferrer"':''}><span><strong>${escapeHtml(obs.source_name)}</strong><small>${escapeHtml(obs.observed_version)} · 综合 ${Math.round(obs.final_score*100)}%</small></span><strong>${obs.is_selected?'✓':'↗'}</strong></a>`).join(''):'<p>尚无版本证据。</p>'}</div><div class="detail-section"><h3>更新记录</h3><div class="timeline">${updates.length?updates.map(u=>`<div class="timeline-item"><i class="${u.acknowledged_at?'ack':'update'}"></i><div><strong>${escapeHtml(u.old_version||'未知')} → ${escapeHtml(u.new_version||'未知')}</strong><small>${formatDate(u.created_at)} · 置信度 ${Math.round((u.confidence||0)*100)}%${u.acknowledged_at?` · 已确认 ${escapeHtml(u.acknowledged_by||'')} ${formatDate(u.acknowledged_at)}`:(u.review_status==='pending'?' · 待复核':u.review_status==='rejected'?' · 已拒绝':u.review_status==='approved'?' · 已应用':(u.review_pending?' · 待复核':' · 未确认'))}</small></div>${(!u.acknowledged_at&&u.review_status!=='pending'&&u.review_status!=='rejected')?`<button type="button" class="button subtle" data-ack="${u.check_id}">确认</button>`:''}</div>`).join(''):'<p>暂无更新记录。</p>'}</div></div><div class="detail-section"><h3>检查历史</h3><div class="timeline">${checks.length?checks.map(c=>`<div class="timeline-item"><i class="${c.status}"></i><div><strong>${escapeHtml(c.selected_version||c.error||'未获得版本')}</strong><small>${formatDate(c.created_at)} · ${STATUS_NAMES[c.status]||c.status}${c.changed?' · 检测到更新':''}</small></div></div>`).join(''):'<p>暂无检查记录。</p>'}</div></div>${item.official_url?`<div class="detail-section"><h3>官方入口</h3><a class="evidence-link" href="${safeExternalUrl(item.official_url)}" target="_blank" rel="noopener noreferrer"><span>${escapeHtml(item.official_url)}</span><strong>↗</strong></a></div>`:''}`;$$('[data-ack]', $('#drawer-body')).forEach(btn=>btn.addEventListener('click',async()=>{try{await api(`/library/checks/${btn.dataset.ack}/acknowledge`,{method:'POST'});toast('已确认该次更新','','success');openLibraryDetail(item);}catch(err){toast('确认失败',err.message,'error');}}));}catch(e){$('#drawer-body').innerHTML=`<div class="empty-state">${escapeHtml(e.message)}</div>`;}
}
function openLibraryModal(item=null){ const form=$('#library-item-form'); form.reset(); form.elements.id.value=item?.id||''; $('#library-modal-title').textContent=item?'编辑监控软件':'添加监控软件'; $('#check-now-row').hidden=!!item; if(item){for(const key of ['name','publisher','official_url','source_type','source_ref','current_version','version_channel','check_interval_minutes','priority'])if(form.elements[key])form.elements[key].value=item[key]??''; form.elements.tags.value=(item.tags||[]).join(', '); form.elements.aliases.value=(item.aliases||[]).join(', '); for(const key of ['version_path','published_at_path','detail_url_path','css_selector','version_regex'])form.elements[key].value=item.source_config?.[key]||''; form.elements.is_enabled.checked=item.is_enabled; form.elements.notify_on_update.checked=item.notify_on_update;} $('#library-item-modal').showModal(); }
async function submitLibraryItem(event){if(isCancelDialogSubmit(event))return;event.preventDefault();const form=event.currentTarget,fd=new FormData(form),id=fd.get('id');const submitBtn=form.querySelector('[type="submit"]');setLoading(submitBtn,true);const body={name:fd.get('name'),publisher:fd.get('publisher')||null,official_url:fd.get('official_url')||null,source_type:fd.get('source_type'),source_ref:fd.get('source_ref')||null,current_version:fd.get('current_version')||null,version_channel:fd.get('version_channel'),check_interval_minutes:Number(fd.get('check_interval_minutes')),priority:Number(fd.get('priority')),tags:listFrom(fd.get('tags')),aliases:listFrom(fd.get('aliases')),source_config:Object.fromEntries(['version_path','published_at_path','detail_url_path','css_selector','version_regex'].map(k=>[k,fd.get(k)]).filter(([,v])=>v)),is_enabled:fd.get('is_enabled')==='on',notify_on_update:fd.get('notify_on_update')==='on',check_now:fd.get('check_now')==='on'};try{await api(id?`/library/items/${id}`:'/library/items',{method:id?'PATCH':'POST',body:JSON.stringify(body)});$('#library-item-modal').close();toast(id?'监控软件已更新':'监控软件已添加',body.check_now&&!id?'检查任务已进入队列':'','success');loadLibrary();}catch(e){toast('保存失败',e.message,'error');}finally{setLoading(submitBtn,false);}}
async function checkLibraryItem(id,button){setLoading(button,true);try{const result=await api(`/library/items/${id}/check`,{method:'POST'});toast('检查任务已创建',result.task_id,'success');loadTasks().catch(()=>{});}catch(e){toast('创建任务失败',e.message,'error');}finally{setLoading(button,false);}}
async function deleteLibraryItem(id){const ok=await confirmDialog({title:'删除监控软件',message:'将同时删除该条目的检查历史与相关观察记录，且不可恢复。',confirmText:'删除条目',danger:true});if(!ok)return;try{await api(`/library/items/${id}`,{method:'DELETE'});toast('已删除','','success');loadLibrary();}catch(e){toast('删除失败',e.message,'error');}}

async function loadImports(){const page=await api(`/library/imports?limit=51&offset=${state.historyOffsets.imports}&hidden_only=${$('#imports-hidden').checked}`);if(!page.length&&state.historyOffsets.imports){state.historyOffsets.imports=Math.max(0,state.historyOffsets.imports-50);return loadImports();}state.imports=page.slice(0,50);renderImports();$('#imports-history-pages').innerHTML=historyPager('imports',page.length>50);}
function renderImports(){ $('#imports-table').innerHTML=state.imports.length?state.imports.map((row,index)=>`<tr data-import-index="${index}"><td><strong>${escapeHtml(row.filename)}</strong><small class="table-sub">${escapeHtml((row.id||'').slice(0,8))}</small></td><td>${statusBadge(row.status)}</td><td>${row.total_rows}</td><td>${row.imported_rows}</td><td>${row.updated_rows}</td><td><span>${row.skipped_rows} / ${row.error_rows}</span></td><td>${formatDate(row.created_at)}</td><td>${duration(row.started_at,row.finished_at)}</td><td>${row.hidden_at || (!row.active_task && ['succeeded','partial','failed'].includes(row.status))?`<button type="button" class="row-action admin-only" data-action="history-import" data-id="${escapeHtml(row.id)}" data-hidden="${!!row.hidden_at}">${row.hidden_at?'恢复':'隐藏'}</button>`:''}</td></tr>`).join(''):'<tr><td class="empty-state" colspan="9">暂无导入记录</td></tr>'; $$('tr[data-import-index]',$('#imports-table')).forEach(row=>{row.classList.add('clickable');row.addEventListener('click',event=>{if(!event.target.closest('[data-action]'))openImportDetail(state.imports[Number(row.dataset.importIndex)]);});}); applyRoleVisibility(); }
function openImportDetail(row){ $('#drawer-title').textContent=`导入 · ${row.filename}`; const errors=row.errors||[]; $('#drawer-body').innerHTML=`<div class="detail-grid"><div class="detail-stat"><span>状态</span><strong>${escapeHtml(STATUS_NAMES[row.status]||row.status)}</strong></div><div class="detail-stat"><span>总行数</span><strong>${row.total_rows}</strong></div><div class="detail-stat"><span>新增</span><strong>${row.imported_rows}</strong></div><div class="detail-stat"><span>更新</span><strong>${row.updated_rows}</strong></div><div class="detail-stat"><span>跳过</span><strong>${row.skipped_rows}</strong></div><div class="detail-stat"><span>错误</span><strong>${row.error_rows}</strong></div></div><div class="detail-section"><h3>错误预览</h3>${errors.length?`<div class="error-list">${errors.map(e=>`<div><strong>${e.row?`第 ${e.row} 行`:'文件级错误'}</strong><small>${escapeHtml(e.name||'')}</small><p>${escapeHtml(e.error||'')}</p></div>`).join('')}</div>`:'<p>没有行级错误。</p>'}</div>`; setDetailDrawer(true); }
async function submitImport(event){if(isCancelDialogSubmit(event))return;event.preventDefault();const form=event.currentTarget,fd=new FormData(form),file=fd.get('file');if(!file?.size){toast('请选择文件','','error');return;}const params=new URLSearchParams({default_interval_minutes:fd.get('default_interval_minutes'),check_after_import:fd.get('check_after_import')==='on'});const button=form.querySelector('[type="submit"]');setLoading(button,true);try{const result=await api(`/library/imports?${params}`,{method:'POST',body:new FormData(form)});$('#import-modal').close();toast('导入任务已创建',`${result.filename} · ${result.task_id}`,'success');setPage('imports');}catch(e){toast('导入失败',e.message,'error');}finally{setLoading(button,false);}}

const TASKS_PAGE_SIZE = 50;
let tasksOffset = 0, tasksRequest = 0;
let collectionMonitorBusy = false;
async function loadCollectionMonitor() {
  if (collectionMonitorBusy || !state.me) return;
  collectionMonitorBusy = true;
  try {
    const [data, tasks] = await Promise.all([api('/discovery/status'), api('/tasks/summary')]);
    const enabled = data.sources.filter(row => row.status !== 'paused');
    const fresh = enabled.filter(row => row.status === 'fresh').length;
    const running = enabled.filter(row => row.latest_run_status === 'running').length;
    const percent = enabled.length ? Math.round(fresh / enabled.length * 100) : 0;
    $('#collection-status').textContent = running ? '正在采集' : enabled.length ? '持续监控' : '已暂停';
    $('#collection-fill').style.width = `${percent}%`;
    $('#collection-meter').setAttribute('aria-valuenow', String(percent));
    $('#collection-caption').textContent = enabled.length ? `${fresh} / ${enabled.length} 来源巡检正常` : '暂无启用的数据源';
    $('#collection-running').textContent = running;
    $('#collection-new').textContent = compactNumber(data.new_24h || 0);
    $('#collection-tasks').textContent = compactNumber(tasks.active || 0);
    $('#collection-updated').textContent = `更新于 ${new Date().toLocaleTimeString('zh-CN', {hour12:false, hour:'2-digit', minute:'2-digit'})}`;
  } catch {
    $('#collection-status').textContent = '同步失败';
    $('#collection-updated').textContent = '同步失败，稍后重试';
  } finally { collectionMonitorBusy = false; }
}

async function loadTasks() {
  const request = ++tasksRequest;
  let offset = tasksOffset;
  const params = new URLSearchParams({limit:String(TASKS_PAGE_SIZE + 1), offset:String(offset)});
  if ($('#tasks-type').value) params.set('task_type', $('#tasks-type').value);
  if ($('#tasks-status').value) params.set('status', $('#tasks-status').value);
  if ($('#tasks-include-hidden').checked) params.set('hidden_only', 'true');
  try {
    let [rows, summary] = await Promise.all([api(`/tasks?${params}`), api('/tasks/summary')]);
    if (request !== tasksRequest) return;
    if (!rows.length && offset) {
      offset = Math.max(0, offset - TASKS_PAGE_SIZE);
      params.set('offset', String(offset));
      rows = await api(`/tasks?${params}`);
      if (request !== tasksRequest) return;
    }
    tasksOffset = offset;
    state.tasks = rows.slice(0, TASKS_PAGE_SIZE);
    renderTasks();
    $('#tasks-prev').disabled = offset === 0;
    $('#tasks-next').disabled = rows.length <= TASKS_PAGE_SIZE;
    $('#tasks-page').textContent = `第 ${Math.floor(offset / TASKS_PAGE_SIZE) + 1} 页`;
    const active = Number(summary.active) || 0;
    const badge = $('#nav-task-badge');
    badge.textContent = active;
    badge.hidden = !active;
  } catch (error) {
    if (request === tasksRequest) throw error;
  }
}
function renderTasks(){ $('#tasks-table').innerHTML=state.tasks.length?state.tasks.map(t=>`<tr><td><strong>${escapeHtml(({ 'library.import':'Excel 导入','library.check_all':'全库检查编排','monitor.check':'版本检查','software.search':'版本溯源搜索','artifact.verify':'制品静态验证'})[t.task_type]||t.task_type)}</strong><small class="table-sub">${escapeHtml((t.id||'').slice(0,8))}</small></td><td>${statusBadge(t.status)}${t.hidden_at?' <span class="badge source">已隐藏</span>':''}</td><td>${t.priority}</td><td>${t.attempt_count}/${t.max_attempts}</td><td>${formatDate(t.created_at)}</td><td>${duration(t.started_at,t.finished_at)}</td><td><span class="task-message" title="${escapeHtml(t.last_error||(t.result && Object.keys(t.result).length ? JSON.stringify(t.result) : '—'))}">${escapeHtml((t.last_error||(t.result && Object.keys(t.result).length ? JSON.stringify(t.result) : '—')).slice(0,120)||'—')}</span></td><td>${t.can_operate && !t.hidden_at && t.task_type!=='artifact.verify' && ['failed','retry'].includes(t.status)?`<button type="button" class="row-action admin-only" data-action="retry-task" data-id="${t.id}" title="重试">↻</button>`:''}${t.can_operate && !t.hidden_at && ['queued','dispatched','retry'].includes(t.status)?`<button type="button" class="row-action admin-only" data-action="cancel-task" data-id="${t.id}" title="取消">×</button>`:''}${t.workspace_id && t.workspace_id===state.me?.workspace?.id && t.hidden_at ? `<button type="button" class="row-action admin-only" data-action="restore-task" data-id="${escapeHtml(t.id)}">恢复</button>` : t.workspace_id && t.workspace_id===state.me?.workspace?.id && ['succeeded','failed','canceled'].includes(t.status)?`<button type="button" class="row-action admin-only" data-action="delete-task" data-id="${escapeHtml(t.id)}" title="隐藏记录">隐藏</button>`:''}</td></tr>`).join(''):'<tr><td class="empty-state" colspan="8">暂无任务</td></tr>';applyRoleVisibility();}

let searchGeneration = 0, searchCreating = false;
function searchStorageKey(){return `radar-search:${state.me?.workspace?.id || ''}:${state.me?.user?.id || ''}`;}
function storeSearch(id, input){
  state.activeSearch = {id, input};
  try { sessionStorage.setItem(searchStorageKey(),JSON.stringify({id,input})); } catch { /* 可在本次页面内继续查看 */ }
}
function savedSearch(){
  if(state.activeSearch?.id) return state.activeSearch;
  try {
    const saved=JSON.parse(sessionStorage.getItem(searchStorageKey())||'null');
    if(saved && typeof saved.id==='string' && saved.input && typeof saved.input.query==='string') return saved;
  } catch { /* 不可用或缓存损坏时不恢复 */ }
  return null;
}
function showSearchError(error){
  $('#search-progress').hidden=true;
  $('#version-search-result').innerHTML=`<div class="empty-hero error"><span>!</span><strong>搜索未完成</strong><p>${escapeHtml(error.message)}</p></div>`;
}
async function loadVersionSearch(){
  if(searchCreating) return;
  const saved=savedSearch(); if(!saved) return;
  state.activeSearch=saved;
  const form=$('#version-search-form');
  for(const key of ['query','publisher','official_url','source_type','source_ref']) if(form.elements[key]) form.elements[key].value=saved.input[key]||'';
  for(const key of ['version_path','css_selector','version_regex']) if(form.elements[key]) form.elements[key].value=saved.input.source_config?.[key]||'';
  const generation=++searchGeneration;
  $('#search-progress').hidden=false;
  try { await pollSearch(saved.id,saved.input,generation); }
  catch(e){if(generation===searchGeneration && state.page==='search') showSearchError(e);}
}
async function submitVersionSearch(event){
  event.preventDefault();const form=event.currentTarget,fd=new FormData(form);
  const body={query:fd.get('query'),publisher:fd.get('publisher')||null,official_url:fd.get('official_url')||null,source_type:fd.get('source_type'),source_ref:fd.get('source_ref')||null,source_config:Object.fromEntries(['version_path','css_selector','version_regex'].map(k=>[k,fd.get(k)]).filter(([,v])=>v))};
  const generation=++searchGeneration, button=$('#run-version-search'); searchCreating=true; setLoading(button,true);$('#search-progress').hidden=false;$('#version-search-result').innerHTML='';
  try{
    const created=await api('/search/resolve',{method:'POST',body:JSON.stringify(body)});
    searchCreating=false;
    if(generation!==searchGeneration)return;
    storeSearch(created.id,body);
    if(state.page==='search') await pollSearch(created.id,body,generation);
  }catch(e){if(generation===searchGeneration && state.page==='search')showSearchError(e);}
  finally{searchCreating=false;setLoading(button,false);}
}
async function pollSearch(id,input,generation){
  for(let i=0;i<60;i++){
    if(generation!==searchGeneration || state.page!=='search')return;
    const row=await api(`/search/requests/${encodeURIComponent(id)}`);
    if(generation!==searchGeneration || state.page!=='search')return;
    if(row.status==='succeeded'){renderVersionSearch(row.result,input);$('#search-progress').hidden=true;return;}
    if(['failed','canceled'].includes(row.status))throw new Error(row.error||'解析任务失败');
    await new Promise(r=>setTimeout(r,1200));
  }
  throw new Error('任务仍在运行，请重新进入此页面继续查看');
}
async function loadQuality(){
  const reviewHidden=$('#review-hidden').checked, artifactHidden=$('#artifact-hidden').checked;
  $('#review-status').disabled=reviewHidden; $('#artifact-status').disabled=artifactHidden;
  const reviewStatus=reviewHidden?'':($('#review-status')?.value??'pending'); const artifactStatus=artifactHidden?'':($('#artifact-status')?.value??'');
  const [summary,reviewPage,artifactPage]=await Promise.all([
    api('/quality/summary'),
    api(`/quality/reviews?limit=51&offset=${state.historyOffsets.review}&hidden_only=${reviewHidden}${reviewStatus?`&status=${encodeURIComponent(reviewStatus)}`:''}`),
    api(`/quality/artifacts?limit=51&offset=${state.historyOffsets.artifact}&hidden_only=${artifactHidden}${artifactStatus?`&status=${encodeURIComponent(artifactStatus)}`:''}`)
  ]);
  let retry=false; if(!reviewPage.length&&state.historyOffsets.review){state.historyOffsets.review=Math.max(0,state.historyOffsets.review-50);retry=true;} if(!artifactPage.length&&state.historyOffsets.artifact){state.historyOffsets.artifact=Math.max(0,state.historyOffsets.artifact-50);retry=true;} if(retry)return loadQuality();
  const reviews=reviewPage.slice(0,50), artifacts=artifactPage.slice(0,50);
  Object.assign(state,{qualitySummary:summary,reviews,artifacts}); renderQuality(); $('#review-history-pages').innerHTML=historyPager('review',reviewPage.length>50); $('#artifact-history-pages').innerHTML=historyPager('artifact',artifactPage.length>50);
}
function riskBadge(row){return `<span class="badge ${escapeHtml(row.severity)}">${escapeHtml(STATUS_NAMES[row.severity]||row.severity)} · ${Math.round(row.risk_score)}</span>`;}
function renderQuality(){
  const q=state.qualitySummary||{};
  $('#quality-metrics').innerHTML=[
    {l:'待复核更新',v:q.pending_reviews||0},{l:'高风险待办',v:q.high_risk_reviews||0},{l:'制品验证中',v:q.artifacts_in_progress||0},{l:'制品失败',v:q.artifact_failures||0}
  ].map(x=>`<div class="mini-metric"><span>${x.l}</span><strong>${compactNumber(x.v)}</strong></div>`).join('');
  const badge=$('#nav-review-badge'); badge.textContent=q.pending_reviews||0; badge.hidden=!Number(q.pending_reviews||0);
  $('#review-table').innerHTML=state.reviews.length?state.reviews.map(row=>{
    const reasons=(row.reasons||[]).slice(0,2).map(x=>x.message).join('；')||'未记录原因';
    return `<tr data-review-id="${row.id}"><td>${riskBadge(row)}</td><td><strong>${escapeHtml(row.software?.name||'未知软件')}</strong><small class="table-sub">${escapeHtml(row.software?.publisher||'发布者未知')}</small></td><td><span class="version-change">${escapeHtml(row.current_version||'未建立基线')} <i>→</i> ${escapeHtml(row.proposed_version)}</span></td><td>${sourceBadge(row.selected_source_type||'unknown')}</td><td><span title="${escapeHtml((row.reasons||[]).map(x=>x.message).join('；'))}">${escapeHtml(reasons.slice(0,120))}</span></td><td>${formatDate(row.created_at)}</td><td><button class="row-action" title="查看复核详情">›</button>${row.hidden_at || row.status!=='pending'?`<button type="button" class="row-action admin-only" data-action="history-review" data-id="${escapeHtml(row.id)}" data-hidden="${!!row.hidden_at}">${row.hidden_at?'恢复':'隐藏'}</button>`:''}</td></tr>`;
  }).join(''):'<tr><td class="empty-state" colspan="7">当前没有匹配的复核记录</td></tr>';
  $$('[data-review-id]',$('#review-table')).forEach(row=>{row.classList.add('clickable');row.addEventListener('click',event=>{if(!event.target.closest('[data-action]'))openReview(row.dataset.reviewId);});});
  $('#artifact-table').innerHTML=state.artifacts.length?state.artifacts.map(row=>`<tr><td><strong>${escapeHtml(row.filename||safeFilename(row.url)||'待下载')}</strong><small class="table-sub" title="${escapeHtml(row.url)}">${escapeHtml(safeHostname(row.url))}</small></td><td>${escapeHtml(row.software?.name||'未关联')}</td><td>${statusBadge(row.status)}</td><td><code title="${escapeHtml(row.sha256||'')}">${escapeHtml((row.sha256||'—').slice(0,18))}${row.sha256?'…':''}</code></td><td><strong>${escapeHtml(row.signature_status||'待检测')}</strong><small class="table-sub">${escapeHtml((row.signer_subject||'').slice(0,70))}</small></td><td>${row.publisher_match===true?'<span class="badge healthy">匹配</span>':row.publisher_match===false?'<span class="badge critical">不匹配</span>':'—'}</td><td>${formatDate(row.finished_at||row.created_at)}</td><td>${!row.hidden_at && !row.active_task && (row.status==='failed'||(['verified','skipped'].includes(row.status)&&row.signature_status==='unsupported_platform'))?`<button type="button" class="row-action admin-only" data-action="retry-artifact" data-id="${row.id}" title="${row.signature_status==='unsupported_platform'?'发送到 Windows 节点复验':'重试'}">↻</button>`:''}${row.hidden_at || (!row.active_task && ['verified','failed','skipped'].includes(row.status))?`<button type="button" class="row-action admin-only" data-action="history-artifact" data-id="${escapeHtml(row.id)}" data-hidden="${!!row.hidden_at}">${row.hidden_at?'恢复':'隐藏'}</button>`:''}</td></tr>`).join(''):'<tr><td class="empty-state" colspan="8">暂无制品验证记录</td></tr>';
  applyRoleVisibility();
}
function firstArtifactCandidate(review){
  const assets=review?.evidence?.selected_metadata?.assets;
  if(!Array.isArray(assets))return null;
  return assets.find(x=>x?.url)||null;
}
async function openReview(id){
  const review=await api(`/quality/reviews/${id}`); state.activeReview=review;
  $('#review-modal-title').textContent=`${review.software?.name||'软件'} · ${review.proposed_version}`;
  const asset=firstArtifactCandidate(review);
  $('#review-detail').innerHTML=`<div class="review-hero"><div>${riskBadge(review)}<h3>${escapeHtml(review.current_version||'未建立基线')} → ${escapeHtml(review.proposed_version)}</h3><p>${escapeHtml(review.selected_source_name||review.selected_source_type||'未知来源')} · 置信度 ${Math.round(Number(review.confidence||0)*100)}%</p></div>${review.selected_source_url?`<a class="button subtle" href="${safeExternalUrl(review.selected_source_url)}" target="_blank" rel="noopener noreferrer">打开原始证据 ↗</a>`:''}</div><div class="review-reasons">${(review.reasons||[]).map(r=>`<div><span>+${Math.round(r.points||0)}</span><strong>${escapeHtml(r.message)}</strong><small>${escapeHtml(JSON.stringify(r.details||{}))}</small></div>`).join('')||'<div class="empty-state">没有风险原因</div>'}</div>${asset?`<div class="artifact-candidate"><div><strong>发现可验证制品</strong><small>${escapeHtml(asset.name||asset.url)}${asset.size?` · ${compactNumber(asset.size)} bytes`:''}</small></div><button class="button subtle admin-only" id="verify-review-artifact">验证安装包</button></div>`:''}<details><summary>完整证据 JSON</summary><pre>${escapeHtml(JSON.stringify(review.evidence||{},null,2))}</pre></details>`;
  $('#review-note').value=review.resolution_note||'';
  ['review-approve','review-reject','review-ignore'].forEach(x=>{$(`#${x}`).hidden=review.status!=='pending'||!['owner','admin'].includes(state.me?.user?.role);});
  $('#review-modal').showModal(); applyRoleVisibility();
  document.getElementById('verify-review-artifact')?.addEventListener('click',()=>openArtifactModal({url:asset.url,expected_sha256:String(asset.digest||'').replace(/^sha256:/i,''),library_item_id:review.library_item_id,review_case_id:review.id}));
}
async function decideReview(action){
  const review=state.activeReview;if(!review)return;const note=$('#review-note').value.trim();
  try{await api(`/quality/reviews/${review.id}/${action}`,{method:'POST',body:JSON.stringify({note})});$('#review-modal').close();toast(action==='approve'?'更新已确认并通知':action==='reject'?'已判定为误报':'已暂时忽略','','success');await loadQuality();}catch(error){toast('处理失败',error.message,'error');}
}
function openArtifactModal(values={}){const form=$('#artifact-form');form.reset();form.elements.url.value=values.url||'';form.elements.expected_sha256.value=values.expected_sha256||'';form.elements.library_item_id.value=values.library_item_id||'';form.elements.review_case_id.value=values.review_case_id||'';form.elements.prefer_windows.checked=false;$('#artifact-modal').showModal();}
async function submitArtifact(event){if(isCancelDialogSubmit(event))return;event.preventDefault();const form=event.currentTarget;const submitBtn=form.querySelector('[type="submit"]');setLoading(submitBtn,true);const fd=new FormData(form);const body={url:String(fd.get('url')||'').trim(),expected_sha256:String(fd.get('expected_sha256')||'').trim()||null,library_item_id:String(fd.get('library_item_id')||'').trim()||null,review_case_id:String(fd.get('review_case_id')||'').trim()||null,prefer_windows:fd.get('prefer_windows')==='on'};try{const result=await api('/quality/artifacts',{method:'POST',body:JSON.stringify(body)});form.reset();$('#artifact-modal').close();toast(result.existing?'已有相同验证记录':'制品验证已排队',result.task_id?`任务 ${result.task_id.slice(0,8)}`:'','success');await loadQuality();}catch(error){toast('创建失败',error.message,'error');}finally{setLoading(submitBtn,false);}}

function renderVersionSearch(result,input){const evidence=result.evidence||[],matches=result.catalog_matches||[],selected=evidence.find(x=>x.normalized_version===result.algorithm?.selected_version)||evidence[0];$('#version-search-result').innerHTML=`<article class="card result-hero"><div><span class="eyebrow">选定结果</span><h2>${escapeHtml(input.query)}</h2><p>${escapeHtml(input.publisher||selected?.metadata?.repo||'')}</p></div><div class="result-version"><span>最新稳定版本</span><strong>${escapeHtml(result.selected_version||'未确定')}</strong>${confidenceBadge(result.confidence)}</div><button class="button primary admin-only" id="add-search-result">加入监控库</button></article><div class="dashboard-grid"><article class="card span-2"><div class="card-header"><div><h2>证据融合</h2><p>${escapeHtml(result.algorithm?.algorithm||'evidence-fusion')} · ${evidence.length} 条候选证据</p></div></div><div class="evidence-stack">${evidence.length?evidence.map((x,i)=>`<div class="evidence-card ${i===0?'selected':''}"><div><span class="badge source">${escapeHtml(x.source_name)}</span><strong>${escapeHtml(x.version)}</strong><small>${escapeHtml(x.published_at?formatDate(x.published_at):'发布时间未知')}</small></div><div class="score-bars"><span style="--score:${Math.round(x.source_trust*100)}%">来源 ${Math.round(x.source_trust*100)}%</span><span style="--score:${Math.round(x.identity_score*100)}%">身份 ${Math.round(x.identity_score*100)}%</span><span style="--score:${Math.round(x.final_score*100)}%">综合 ${Math.round(x.final_score*100)}%</span></div>${x.source_url?`<a href="${safeExternalUrl(x.source_url)}" target="_blank" rel="noopener noreferrer">查看原始证据 ↗</a>`:''}</div>`).join(''):'<div class="empty-state">没有获得可验证的版本证据；请补充官方 URL、GitHub 仓库、WinGet ID 或更新 Feed。</div>'}</div></article><article class="card"><div class="card-header"><div><h2>目录候选</h2><p>名称相近的软件商店记录</p></div></div><div class="match-list">${matches.length?matches.slice(0,10).map(x=>`<div><strong>${escapeHtml(x.name)}</strong><small>${escapeHtml(x.version||'版本未知')} · ${escapeHtml(SOURCE_NAMES[x.source]||x.source)}</small></div>`).join(''):'<div class="empty-state">没有目录候选</div>'}</div></article></div>`;applyRoleVisibility();$('#add-search-result')?.addEventListener('click',()=>openLibraryModal({name:input.query,publisher:input.publisher,official_url:input.official_url,source_type:input.source_type,source_ref:input.source_ref,current_version:result.selected_version,version_channel:'stable',check_interval_minutes:360,priority:70,tags:[],aliases:[],source_config:input.source_config,is_enabled:true,notify_on_update:true}));}


function formatSeconds(value){
  const n=Number(value||0); if(!Number.isFinite(n)||n<=0)return '0 秒';
  if(n<60)return `${Math.round(n)} 秒`; if(n<3600)return `${Math.round(n/60)} 分钟`; if(n<86400)return `${(n/3600).toFixed(n<7200?1:0)} 小时`; return `${(n/86400).toFixed(1)} 天`;
}
function formatBytes(value){
  let n=Number(value||0); if(!Number.isFinite(n)||n<=0)return '0 B'; const units=['B','KB','MB','GB','TB']; let i=0; while(n>=1024&&i<units.length-1){n/=1024;i++;} return `${n.toFixed(i?1:0)} ${units[i]}`;
}
function runtimeStatusBadge(status){
  const labels={healthy:'健康',degraded:'需关注',critical:'严重',available:'可用',unavailable:'不可用'};
  return `<span class="runtime-pill ${escapeHtml(status)}"><i></i>${escapeHtml(labels[status]||status)}</span>`;
}
function taskStatusCount(counts,key){return Number(counts?.[key]||0);}

async function loadMonitoring(){
  if(!['owner','admin'].includes(state.me?.user?.role))return;
  const hours=Number($('#monitoring-window')?.value||24); const bucket=hours<=6?10:hours<=24?30:hours<=72?60:180;
  // Load independently so one endpoint failure still surfaces a clear message instead of a blank page.
  const [summaryResult, timelineResult] = await Promise.allSettled([
    api(`/system/monitoring/summary?hours=${hours}`),
    api(`/system/monitoring/timeline?hours=${hours}&bucket_minutes=${bucket}`),
  ]);
  if (summaryResult.status === 'rejected') throw summaryResult.reason;
  state.runtimeSummary = summaryResult.value;
  if (timelineResult.status === 'fulfilled') {
    state.runtimeTimeline = timelineResult.value;
  } else {
    state.runtimeTimeline = { points: [], hours, bucket_minutes: bucket, truncated: false };
    toast('运行趋势加载失败', timelineResult.reason?.message || 'timeline 接口异常', 'error');
  }
  renderMonitoring(); configureMonitoringTimer();
}
function configureMonitoringTimer(){
  clearInterval(state.monitoringTimer); state.monitoringTimer=null; if(state.page!=='monitoring')return;
  const seconds=Number($('#monitoring-refresh-rate')?.value||0); if(seconds>0)state.monitoringTimer=setInterval(()=>{if(document.visibilityState==='visible'&&state.page==='monitoring')loadMonitoring().catch(()=>{});},seconds*1000);
}
function renderMonitoring(){
  const s=state.runtimeSummary,t=state.runtimeTimeline;if(!s)return;
  const alerts=s.alerts||[],critical=alerts.filter(x=>x.severity==='critical').length,warning=alerts.filter(x=>x.severity==='warning').length;
  const banner=$('#runtime-status-banner'); banner.className=`runtime-status-banner ${s.overall_status}`;
  banner.innerHTML=`<span class="runtime-status-orb"></span><div><strong>${s.overall_status==='healthy'?'系统运行健康':s.overall_status==='critical'?'系统存在严重问题':'系统需要关注'}</strong><p>${critical?`${critical} 个严重问题`:warning?`${warning} 个警告`:'所有关键组件均通过当前检测'} · 监控窗口 ${s.window_hours} 小时</p></div><small id="monitoring-updated-at">更新于 ${formatDate(s.generated_at)}</small>`;
  const task=s.tasks||{},services=s.services||{},notify=s.notifications||{},sources=s.sources||{},db=s.database||{},nats=s.messaging||{};
  const metrics=[
    {label:'健康服务实例',value:`${services.healthy_instance_count||0}`,foot:`${services.missing_core_services?.length||0} 个核心服务缺失`,type:'server',tone:(services.missing_core_services?.length?'bad':'good')},
    {label:'任务积压',value:compactNumber(task.backlog||0),foot:`最老等待 ${formatSeconds(task.oldest_backlog_age_seconds)}`,type:'update',tone:(task.backlog>=500?'bad':task.backlog>=100?'warn':'good')},
    {label:'任务 P95',value:task.duration_p95_seconds==null?'—':formatSeconds(task.duration_p95_seconds),foot:`成功率 ${task.success_rate==null?'—':task.success_rate.toFixed(1)+'%'}`,type:'gauge',tone:(task.success_rate!=null&&task.success_rate<90?'bad':'good')},
    {label:'通知成功率',value:notify.delivery_success_rate==null?'—':`${notify.delivery_success_rate.toFixed(1)}%`,foot:`待发送 ${compactNumber(notify.pending||0)} · 死信 ${notify.dead_in_window||0}`,type:'mail',tone:(notify.dead_in_window?'warn':'good')},
    {label:'健康来源',value:`${sources.healthy_count||0}/${sources.sources?.length||0}`,foot:`平均健康分 ${sources.average_health_score??'—'}`,type:'health',tone:(sources.unhealthy_count?'warn':'good')},
    {label:'基础设施',value:(db.available&&nats.available)?'在线':'异常',foot:`DB ${formatMs(db.latency_ms)} · NATS ${formatMs(nats.latency_ms)}`,type:'software',tone:(db.available&&nats.available?'good':'bad')}
  ];
  $('#runtime-metrics').innerHTML=metrics.map(item=>`<article class="metric-card runtime ${item.tone}"><div class="metric-top"><span class="metric-label">${item.label}</span><span class="metric-icon">${metricIcon(item.type)}</span></div><strong class="metric-value">${escapeHtml(item.value)}</strong><small>${escapeHtml(item.foot)}</small></article>`).join('');
  const winLabel=s.window_hours===6?'过去 6 小时':s.window_hours===72?'过去 3 天':s.window_hours===168?'过去 7 天':'过去 24 小时';
  const sub=$('#runtime-task-subtitle'); if(sub)sub.textContent=winLabel;
  renderRuntimeChart(t?.points||[]); renderRuntimeAlerts(alerts); renderRuntimeComponents(s); renderRuntimeServices(services); renderRuntimeQueues(task); renderRuntimeSources(sources);
  const badge=$('#nav-monitor-badge');badge.textContent=critical+warning;badge.hidden=!(critical+warning);
  $('#runtime-truncated-note').textContent=(task.truncated||notify.truncated||t?.truncated)?'部分统计达到安全行数上限，已标记为截断。':'';
}
function renderRuntimeChart(points){
  const el=$('#runtime-task-chart'); if(!el)return;
  // 调色板随主题切换，与 styles.css 中 .legend-*/.rline 的深色覆盖保持一致。
  const dark = document.documentElement.dataset.theme === 'dark';
  const chips=[['tasks_created', dark?'#0a84ff':'#007AFF','创建'],['tasks_succeeded', dark?'#30d158':'#34C759','成功'],['tasks_failed', dark?'#ff453a':'#FF3B30','失败']];
  const total=k=>points.reduce((sum,p)=>sum+(Number(p?.[k])||0),0);
  $('#legend-created-value').textContent=total('tasks_created');
  $('#legend-success-value').textContent=total('tasks_succeeded');
  $('#legend-failed-value').textContent=total('tasks_failed');
  const flat=points.flatMap(p=>[Number(p?.tasks_created)||0,Number(p?.tasks_succeeded)||0,Number(p?.tasks_failed)||0]);
  if(!points.length||flat.every(v=>v===0)){
    el.innerHTML='<div class="runtime-empty"><strong>暂无任务数据</strong><span>当前时间范围内没有任务活动</span></div>';
    return;
  }
  // macOS 风格：单一左侧整数刻度轴，无坐标轴线和刻度；0 基线离底边留白。
  const w=Math.max(320,el.clientWidth), h=238, pad={l:46,r:18,t:24,b:38};
  const plotW=w-pad.l-pad.r, plotH=h-pad.t-pad.b;
  const rawMax=Math.max(1,...flat);
  const niceSteps=[1,2,5,10,20,25,50,100,200,250,500,1000,2000,2500,5000,10000,20000,25000,50000,100000,200000,250000,500000,1000000,2000000,2500000,5000000,10000000];
  const step=niceSteps.find(s=>rawMax/s<=4)??niceSteps[niceSteps.length-1];
  const top=Math.max(1,step*Math.ceil(rawMax/step));
  const ticks=[];for(let v=0;v<=top;v+=step)ticks.push(v);
  const x=i=>pad.l+(i/(Math.max(1,points.length-1)))*plotW;
  const y=v=>pad.t+(0.05+0.88*(1-(Number(v||0)/top)))*plotH;
  const path=key=>{const pts=points.map((p,i)=>[x(i),y(p[key])]);let d=`M${pts[0][0].toFixed(1)},${pts[0][1].toFixed(1)}`;for(let i=1;i<pts.length;i++){const mx=((pts[i-1][0]+pts[i][0])/2).toFixed(1),my=((pts[i-1][1]+pts[i][1])/2).toFixed(1);d+=` Q${pts[i-1][0].toFixed(1)},${pts[i-1][1].toFixed(1)} ${mx},${my}`;}d+=` L${pts[pts.length-1][0].toFixed(1)},${pts[pts.length-1][1].toFixed(1)}`;return d;};
  const fmt=d=>new Intl.DateTimeFormat('zh-CN',{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',hour12:false}).format(d);
  const grid=ticks.map(v=>{const yy=y(v).toFixed(1);return `<line class="grid-line" x1="${pad.l}" x2="${w-pad.r}" y1="${yy}" y2="${yy}"/><text class="y-label" x="${pad.l-10}" y="${(Number(yy)+4).toFixed(1)}" text-anchor="end">${v}</text>`;}).join('');
  const lines=points.length===1?chips.map(([key,c])=>`<circle class="pt-dot" cx="${x(0).toFixed(1)}" cy="${y(points[0][key]).toFixed(1)}" r="3" fill="${c}"/>`).join(''):chips.map(([key])=>`<path class="rline ${key==='tasks_created'?'created':key==='tasks_succeeded'?'success':'failed'}" d="${path(key)}"/>`).join('');
  const xIdx=[...new Set([0,Math.floor((points.length-1)/2),points.length-1])];
  // 末位刻度右对齐（x=w-pad.r 处 middle 锚点半宽越出 viewBox 被 overflow 裁切）；单点时首尾同为 0 号仍用 middle。
  const xLabels=xIdx.map(i=>{const d=parseInstant(points[i].timestamp);const anchor=(i===points.length-1&&i!==0)?'end':'middle';return `<text class="x-label" x="${x(i).toFixed(1)}" y="${h-10}" text-anchor="${anchor}">${d?fmt(d):'—'}</text>`;}).join('');
  const dots=chips.map(([key,c])=>`<circle id="hover-dot-${key}" r="3" cx="0" cy="0" fill="${c}" stroke="#fff" stroke-width="1.5"/>`).join('');
  el.innerHTML=`<svg class="runtime-svg" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" role="img" aria-label="任务吞吐图">${grid}${lines}<g id="hover-marks" visibility="hidden"><line id="hover-ref" x1="0" x2="0" y1="${pad.t}" y2="${pad.t+plotH}"/><g id="hover-dots">${dots}</g></g>${xLabels}<rect id="hover-hit" x="${pad.l}" y="${pad.t}" width="${plotW}" height="${plotH}" fill="transparent"/></svg><div class="mac-tip" hidden></div>`;
  const svg=el.querySelector('svg'), marks=svg.querySelector('#hover-marks'), hit=svg.querySelector('#hover-hit'), ref=svg.querySelector('#hover-ref'), tip=el.querySelector('.mac-tip');
  hit.addEventListener('mousemove', ev=>{
    const rect=svg.getBoundingClientRect();
    const t=(ev.clientX-rect.left-pad.l)/plotW;
    const i=Math.min(points.length-1,Math.max(0,Math.round(t*(points.length-1))));
    if(!isFinite(i))return;
    const cx=x(i);
    const vals=chips.map(([key])=>Number(points[i][key])||0);
    const cy=y(Math.max(...vals));
    chips.forEach(([key,color])=>{const dot=svg.querySelector(`#hover-dot-${key}`);dot.setAttribute('cx',cx);dot.setAttribute('cy',y(points[i][key]));});
    ref.setAttribute('x1',cx);ref.setAttribute('x2',cx);
    marks.setAttribute('visibility','visible');
    const d=parseInstant(points[i].timestamp);
    tip.innerHTML=`<div class="mac-tip-time">${d?fmt(d):'—'}</div>${chips.map(([key,color,label])=>`<div class="mac-tip-row"><i style="background:${color}"></i><span>${label}</span><b>${Number(points[i][key])||0}</b></div>`).join('')}`;
    tip.hidden=false;
    const tipH=tip.offsetHeight||96;
    const below=(cy-12)<tipH+8;
    const left=Math.min(w-(tip.offsetWidth/2+8),Math.max(tip.offsetWidth/2+8,cx));
    tip.style.left=`${left.toFixed(1)}px`;
    tip.style.top=below?`${(cy+14).toFixed(1)}px`:`${(cy-12).toFixed(1)}px`;
    tip.style.transform=below?'translate(-50%,0)':'translate(-50%,-100%)';
  });
  el.addEventListener('mouseleave',()=>{marks.setAttribute('visibility','hidden');tip.hidden=true;});
}
function renderRuntimeAlerts(alerts){
  $('#runtime-alert-count').textContent=alerts.length; $('#runtime-alert-list').innerHTML=alerts.length?alerts.map(a=>`<div class="runtime-alert ${escapeHtml(a.severity)}"><span>${a.severity==='critical'?'!':'△'}</span><div><strong>${escapeHtml(a.title)}</strong><p>${escapeHtml(a.detail)}</p>${a.action?`<small>${escapeHtml(a.action)}</small>`:''}</div></div>`).join(''):'<div class="runtime-empty-ok"><span>✓</span><strong>当前没有活动告警</strong><small>所有关键组件均在阈值范围内。</small></div>';
}
function runtimeStat(label,value,sub=''){return `<div class="runtime-stat"><span>${escapeHtml(label)}</span><strong>${escapeHtml(value)}</strong>${sub?`<small>${escapeHtml(sub)}</small>`:''}</div>`;}
function renderRuntimeComponents(s){
  const n=s.messaging||{},server=n.server||{},js=n.jetstream||{};$('#runtime-nats-status').innerHTML=runtimeStatusBadge(n.available?'available':'unavailable');
  $('#runtime-nats-body').innerHTML=n.available?[runtimeStat('连接',compactNumber(server.connections)),runtimeStat('慢消费者',compactNumber(server.slow_consumers)),runtimeStat('JetStream 消息',compactNumber(js.messages),`${js.streams||0} streams · ${js.consumers||0} consumers`),runtimeStat('存储',formatBytes(js.storage_bytes),`内存 ${formatBytes(js.memory_bytes)}`),runtimeStat('流量',`${formatBytes(server.in_bytes)} / ${formatBytes(server.out_bytes)}`,'入站 / 出站'),runtimeStat('版本',server.version||'—',server.uptime||'')].join(''):`<div class="component-error">${escapeHtml(n.error||'NATS 不可用')}</div>`;
  const d=s.database||{},stats=d.statistics||{},activity=d.activity||{};$('#runtime-db-status').innerHTML=runtimeStatusBadge(d.available?'available':'unavailable');
  $('#runtime-db-body').innerHTML=d.available?[runtimeStat('连接延迟',`${d.latency_ms??'—'} ms`,d.dialect),runtimeStat('连接池',`${d.pool?.checked_out??'—'} 使用中`,`${d.pool?.checked_in??'—'} 空闲 · 上限 ${d.pool?.size??'—'}`),runtimeStat('缓存命中',stats.cache_hit_ratio==null?'—':`${Number(stats.cache_hit_ratio).toFixed(2)}%`),runtimeStat('事务',compactNumber((stats.xact_commit||0)+(stats.xact_rollback||0)),`回滚 ${compactNumber(stats.xact_rollback||0)}`),runtimeStat('活动连接',compactNumber(activity.active||0),`空闲 ${compactNumber(activity.idle||0)}`),runtimeStat('等待连接',compactNumber(d.waiting_connections||0),`死锁 ${compactNumber(stats.deadlocks||0)}`)].join(''):`<div class="component-error">${escapeHtml(d.error||'数据库不可用')}</div>`;
  const nfy=s.notifications||{};$('#runtime-notify-status').innerHTML=runtimeStatusBadge(nfy.dead_in_window||nfy.delivery_over_60s||Number(nfy.oldest_pending_age_seconds)>60?'degraded':'healthy');$('#runtime-notify-body').innerHTML=[runtimeStat('启用渠道',`${nfy.enabled_channel_count||0}/${nfy.channel_count||0}`),runtimeStat('待发送',compactNumber(nfy.pending||0),`最老 ${formatSeconds(nfy.oldest_pending_age_seconds)}`),runtimeStat('窗口内发送',compactNumber(nfy.sent_in_window||0)),runtimeStat('死信',compactNumber(nfy.dead_in_window||0)),runtimeStat('成功率',nfy.delivery_success_rate==null?'—':`${nfy.delivery_success_rate.toFixed(1)}%`),runtimeStat('重试中',compactNumber(taskStatusCount(nfy.counts,'retry'))),runtimeStat('投递等待 P95',nfy.delivery_latency_p95_seconds==null?'—':formatSeconds(nfy.delivery_latency_p95_seconds)),runtimeStat('超过 60 秒',compactNumber(nfy.delivery_over_60s||0),nfy.delivery_latency_truncated?'最近一万条样本':'窗口内投递样本')].join('');
}
function renderRuntimeServices(data){
  $('#runtime-service-note').textContent=`${data.healthy_instance_count||0} 健康 · ${data.stale_instance_count||0} 过期 · 阈值 ${data.stale_after_seconds||0}s`;
  $('#runtime-services-table').innerHTML=data.instances?.length?data.instances.map(row=>{const started=parseInstant(row.started_at);return `<tr><td><strong>${escapeHtml(row.service_name)}</strong></td><td><span class="badge source">${escapeHtml(row.lane||'default')}</span></td><td><code>${escapeHtml(row.id.slice(-12))}</code></td><td>${escapeHtml(row.hostname)}</td><td>${row.process_id}</td><td>${formatSeconds(started?(Date.now()-started.getTime())/1000:0)}</td><td>${relativeTime(row.last_seen_at)}</td><td>${runtimeStatusBadge(row.healthy?'healthy':'critical')}</td></tr>`;}).join(''):'<tr><td class="empty-state" colspan="8">尚未收到服务心跳；请确认后台进程已启动。</td></tr>';
}
function renderRuntimeQueues(task){
  $('#runtime-queues-table').innerHTML=task.queue_subjects?.length?task.queue_subjects.map(row=>`<tr><td><code>${escapeHtml(row.subject)}</code></td><td><strong>${compactNumber(row.total)}</strong></td><td>${compactNumber(row.statuses?.queued||0)}</td><td>${compactNumber(row.statuses?.dispatched||0)}</td><td>${compactNumber(row.statuses?.running||0)}</td><td>${compactNumber(row.statuses?.retry||0)}</td><td>${formatSeconds(row.oldest_age_seconds)}</td></tr>`).join(''):'<tr><td class="empty-state" colspan="7">当前没有积压任务</td></tr>';
}
function renderRuntimeSources(data){
  $('#runtime-sources-table').innerHTML=data.sources?.length?data.sources.map(row=>`<tr><td><strong>${escapeHtml(SOURCE_NAMES[row.source]||row.source)}</strong></td><td>${healthStatusBadge(row.status)}</td><td>${Math.round(row.health_score||0)}%</td><td>${row.last_http_status??'—'}</td><td>${row.last_latency_ms==null?'—':`${Math.round(row.last_latency_ms)} ms`}</td><td>${relativeTime(row.last_success_at)}</td></tr>`).join(''):'<tr><td class="empty-state" colspan="6">暂无来源状态</td></tr>';
}
async function copyRuntimeDiagnostics(){
  if(!state.runtimeSummary)return; const safe={generated_at:state.runtimeSummary.generated_at,overall_status:state.runtimeSummary.overall_status,alerts:state.runtimeSummary.alerts,services:state.runtimeSummary.services,tasks:state.runtimeSummary.tasks,notifications:state.runtimeSummary.notifications,sources:state.runtimeSummary.sources,database:state.runtimeSummary.database,messaging:state.runtimeSummary.messaging};
  await navigator.clipboard.writeText(JSON.stringify(safe,null,2));toast('诊断信息已复制','不包含账号密码和通知密钥','success');
}
let runtimeChartResizeTimer;
window.addEventListener('resize',()=>{
  if(state.page!=='monitoring')return;
  if(runtimeChartResizeTimer)clearTimeout(runtimeChartResizeTimer);
  runtimeChartResizeTimer=setTimeout(()=>renderRuntimeChart(state.runtimeTimeline?.points||[]),150);
});

/* ===== 软件热度（百度凤巢关键词月均搜索量） ===== */
// 导出走 fetch+blob：端点在尚无完成查询时返回 404 JSON，location.assign 整页跳转
// 会把管理后台替换成浏览器原生 JSON 错误页；失败时用 toast 反馈并停留在本页。
async function exportHeatExcel(){
  try{
    const response=await fetch(appUrl('/api/v1/heat/export.xlsx'));
    if(!response.ok){
      let detail=`请求失败 ${response.status}`;
      try{const data=await response.json();detail=formatApiDetail(data.detail??data,detail);}catch{ /* 非 JSON 错误体沿用状态码 */ }
      throw new Error(detail);
    }
    const disposition=response.headers.get('content-disposition')||'';
    const named=disposition.match(/filename="?([^";]+)"?/);
    const blob=await response.blob();
    const url=URL.createObjectURL(blob);
    const a=document.createElement('a');
    a.href=url; a.download=named?named[1]:'software_heat.xlsx';
    document.body.appendChild(a); a.click(); a.remove();
    URL.revokeObjectURL(url);
    toast('已导出 Excel','','success');
  }catch(error){ toast('导出失败',error.message,'error'); }
}
async function loadHeat(){
  const [settings, rank, runs] = await Promise.all([
    api('/heat/settings'), api('/heat/rank'), api('/heat/runs?limit=12')
  ]);
  state.heatSettings = settings;
  state.heat = {rank, runs};
  renderHeat();
}
function heatStatusLabel(run){
  const status = run?.status;
  if (!status) return '未运行';
  if (status === 'succeeded') return '查询成功';
  if (status === 'auth_failed') return '登录态失效';
  if (status === 'running') return '查询中';
  return '查询失败';
}
function heatDeltaHtml(item){
  if (item.prev_pv == null) return '<span class="heat-delta flat">—</span>';
  const d = item.monthly_pv - item.prev_pv;
  if (d === 0) return '<span class="heat-delta flat">→ 持平</span>';
  const css = d > 0 ? 'up' : 'down';
  return `<span class="heat-delta ${css}">${d > 0 ? '↑' : '↓'} ${compactNumber(Math.abs(d))}</span>`;
}
function heatTrack(values, width = 96, height = 24){
  const vals = (values || []).map(v => Number(v)).filter(v => Number.isFinite(v));
  if (vals.length < 2) return '<span class="heat-spark-empty">—</span>';
  const max = Math.max(...vals), min = Math.min(...vals);
  const span = (max - min) || 1;
  const step = width / (vals.length - 1);
  const pts = vals.map((v, i) => `${(i * step).toFixed(1)},${(height - 2 - (height - 5) * ((v - min) / span)).toFixed(1)}`);
  const area = `M0,${height} L${pts.join(' L')} L${width},${height} Z`;
  return `<svg class="heat-spark" viewBox="0 0 ${width} ${height}" width="${width}" height="${height}" aria-hidden="true"><path d="${area}" fill="rgba(91,92,226,.07)"/><polyline points="${pts.join(' ')}" fill="none" stroke="var(--primary)" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
}
function renderHeat(){
  const rank = state.heat?.rank || {run: null, items: []};
  const run = rank.run || null;
  const items = rank.items || [];
  const settings = state.heatSettings || {};
  const running = !!settings.running;
  const statusValue = running ? '查询进行中' : heatStatusLabel(run);
  const statusCls = running ? 'running' : !run ? 'unknown' : run.status === 'succeeded' ? 'succeeded' : 'failed';
  const metrics = [
    {label:'软件实体', value:run ? run.total_keywords : 0, foot:'本次查询的关键词数（全量）'},
    {label:'有搜索数据', value:run ? run.with_data : 0, foot:'月均搜索量大于 0 的软件'},
    {label:'数据时间', value:run ? formatDate(run.finished_at || run.started_at) : '—', foot: run?.finished_at ? '' : '等待首次查询'},
    {label:'查询状态', badge:`<span class="badge ${statusCls}">${escapeHtml(statusValue)}</span>`, value:statusValue, foot: run?.message || (settings.cookie_set ? '已启用' : '请先在系统设置启用并配置')}
  ];
  $('#heat-metrics').innerHTML = metrics.map(x => `<div class="mini-metric"><span>${x.label}</span><strong>${x.badge || (typeof x.value === 'number' ? compactNumber(x.value) : escapeHtml(String(x.value)))}</strong><small>${escapeHtml(x.foot)}</small></div>`).join('');
  const sortType = $('#heat-sort')?.value || 'pv';
  const order = $('#heat-order')?.value === 'asc' ? 1 : -1;
  const sorted = [...items];
  if (sortType === 'name') sorted.sort((a, b) => a.name.localeCompare(b.name, 'zh-CN') * order);
  else if (sortType === 'change') sorted.sort((a, b) => ((a.monthly_pv - (a.prev_pv ?? a.monthly_pv)) - (b.monthly_pv - (b.prev_pv ?? b.monthly_pv))) * order);
  else sorted.sort((a, b) => (a.monthly_pv - b.monthly_pv) * order || a.name.localeCompare(b.name, 'zh-CN') * order);
  if (!sorted.length) {
    $('#heat-table').innerHTML = `<tr><td class="empty-state" colspan="5">${run?.status === 'auth_failed' ? '最近一次查询登录态失效 — 请同事前往「系统设置 → 软件热度」更新百度凤巢凭据' : (running ? '查询进行中，完成后将自动展示榜单…' : '暂无热度数据 — 在系统设置启用「软件热度」并配置百度凤巢凭据后，系统将定时全量查询')}</td></tr>`;
    $('#heat-note').textContent = run?.status === 'auth_failed' ? '最近一次查询登录态失效，请更新 Cookie' : '等待首次查询…';
    return;
  }
  const peak = sorted.reduce((max, row) => row.status === 'ok' ? Math.max(max, Number(row.monthly_pv) || 0) : max, 1);
  $('#heat-table').innerHTML = sorted.map((item, i) => {const zero = item.status !== 'ok' || !Number(item.monthly_pv); return `<tr class="clickable" data-heat-name="${escapeHtml(item.name)}" title="点击查看 «${escapeHtml(item.name)}» 的版本溯源"><td><span class="heat-rank ${i < 3 ? 'top' : ''}">${i + 1}</span></td><td><div class="software-cell"><span class="software-icon">${escapeHtml(initials(item.name))}</span><div><strong>${escapeHtml(item.name)}</strong></div></div></td><td><strong class="${zero ? 'heat-zero' : 'heat-pv'}">${zero ? '—' : compactNumber(item.monthly_pv)}</strong>${zero ? '' : `<span class="heat-volume" aria-hidden="true"><i style="width:${100 * item.monthly_pv / peak}%"></i></span>`}</td><td>${heatDeltaHtml(item)}</td><td>${heatTrack(item.sparkline)}</td></tr>`;}).join('');
  let note = `${sorted.length} 条${sorted.length >= 500 ? '（展示上限 500 条）' : ''} · 数据来源 ${formatDate(run?.finished_at || run?.started_at)} 的查询 · 每 ${settings.interval_hours || 12} 小时自动更新 · 口径：百度凤巢关键词月均搜索量（用户搜索意向指数），非安装量/下载量`;
  if (settings.last_run_status === 'auth_failed') note += ' · 最近一次查询登录态失效，榜单保留上一次成功数据';
  $('#heat-note').textContent = note;
}
async function openHeatTrace(name){
  const query = String(name || '').trim();
  if (!query) return;
  if (state.page !== 'search') setPage('search');
  const form = $('#version-search-form');
  const input = form?.elements?.query;
  if (input) input.value = query;
  $('#version-search-result').innerHTML = '<div class="empty-hero"><span>⌕</span><strong>准备溯源</strong><p>正在创建解析任务…</p></div>';
  if (form) form.requestSubmit();
}
async function loadHeatSettings(){
  const s = await api('/heat/settings');
  state.heatSettings = s;
  if (!$('#heat-enabled')) return;
  $('#heat-enabled').checked = !!s.is_enabled;
  $('#heat-interval').value = s.interval_hours;
  $('#heat-retention').value = s.retention_days;
  $('#heat-cookie').placeholder = s.cookie_set ? '已配置（留空表示不修改）' : '粘贴百度营销后台的最新 Cookie';
  $('#heat-user-id').placeholder = s.user_id_set ? '已配置（留空表示不修改）' : '31854803';
  $('#heat-token').placeholder = s.token_set ? '已配置（留空表示不修改）' : '431537618';
  renderHeatSettingsStatus(s);
}
function renderHeatSettingsStatus(s){
  const parts = [s.is_enabled ? '功能已启用' : '功能已关闭'];
  if (s.cookie_set) parts.push('凭据已配置');
  if (s.running) parts.push('查询进行中…');
  if (s.last_run_at) parts.push(`上次查询 ${formatDate(s.last_run_at)} · ${s.last_run_status === 'succeeded' ? '成功' : s.last_run_status === 'auth_failed' ? '登录态失效' : s.last_run_status === 'failed' ? '失败' : '—'}`);
  if (s.last_run_error) parts.push(`错误：${s.last_run_error}`);
  $('#heat-settings-status').innerHTML = parts.map(p => escapeHtml(p)).join(' · ') || '尚未配置。';
}
async function saveHeatSettings(){
  const body = {
    is_enabled: $('#heat-enabled').checked,
    interval_hours: Number($('#heat-interval').value) || 12,
    retention_days: Number($('#heat-retention').value) || 30
  };
  const cookie = $('#heat-cookie').value.trim();
  const userId = $('#heat-user-id').value.trim();
  const token = $('#heat-token').value.trim();
  if (cookie) body.cookie = cookie;
  if (userId) body.user_id = userId;
  if (token) body.token = token;
  const s = await api('/heat/settings', {method: 'PATCH', body: JSON.stringify(body)});
  state.heatSettings = s;
  $('#heat-cookie').value = ''; $('#heat-user-id').value = ''; $('#heat-token').value = '';
  renderHeatSettingsStatus(s);
  toast('软件热度配置已保存', cookie ? '凭据已加密存储' : '', 'success');
  if (cookie) loadHeat().catch(() => {});
}
async function triggerHeatRun(btn){
  // 先禁用再发请求：POST 往返期间快速双击会重复提交全量凤巢查询任务。
  if (btn) setLoading(btn, true);
  try { await api('/heat/run', {method: 'POST'}); toast('查询任务已启动', '全量查询将在后台执行，完成后此处自动刷新', 'success'); }
  catch (e) { toast('启动失败', e.message, 'error'); if (btn) setLoading(btn, false); return; }
  const started = Date.now();
  const tick = setInterval(async () => {
    try {
      const s = await api('/heat/settings');
      if (!s.running) {
        clearInterval(tick);
        if (btn) setLoading(btn, false);
        await loadHeat();
        return;
      }
    } catch { /* keep polling */ }
    if (Date.now() - started > 30 * 60 * 1000) { clearInterval(tick); if (btn) setLoading(btn, false); }
  }, 5000);
}


/* ===== 定向监控版块（名单 / 匹配 / 未匹配） ===== */
async function loadTargetedWatch(){
  const sequence = ++state.twLoadSequence;
  const query = new URLSearchParams({limit: '50', offset: String(state.twOffset),
    match_status: $('#tw-filter').value, updates_offset: String(state.twUpdatesOffset)});
  $('#tw-meta').textContent = '正在刷新…';
  try {
    const page = await api(`/targeted-watch/overview?${query}`);
    if (sequence !== state.twLoadSequence) return;
    state.twPage = page; state.twEntries = page.items; state.twUnmatched = page.unmatched;
    state.twUpdates = page.updates;
    renderTargetedWatch();
  } catch (error) {
    if (sequence !== state.twLoadSequence) return;
    $('#tw-meta').textContent = '加载失败，请点击刷新重试';
    if (!state.twPage) {
      $('#tw-table').innerHTML = '<tr><td colspan="4" class="empty-state">加载失败，请点击刷新重试</td></tr>';
      $('#tw-updates-table').innerHTML = '<tr><td colspan="4" class="empty-state">更新记录暂时不可用</td></tr>';
      $('#tw-unmatched').innerHTML = '<tr><td colspan="2" class="empty-state">未匹配名单暂时不可用</td></tr>';
    }
    throw error;
  }
}
function renderTargetedWatch(){
  const page = state.twPage;
  if (!page) return;
  const entries = state.twEntries || [], summary = page.summary;
  const items = [
    {l:'名单条目', v:summary.entries}, {l:'已匹配条目', v:summary.matched_entries},
    {l:'绑定商店条目', v:summary.bindings}, {l:'未匹配名称', v:summary.unmatched_names},
    {l:'近 24 小时版本更新', v:summary.updates_24h},
  ];
  $('#tw-metrics').innerHTML = items.map(x=>`<div class="mini-metric"><span>${x.l}</span><strong>${compactNumber(x.v)}</strong></div>`).join('');
  const verification = page.verification;
  if (verification) {
    $('#tw-verification').textContent = `${verification.watch_enabled ? `重点复查周期 ${verification.interval_minutes} 分钟` : '重点自动复查已关闭'}；活跃绑定 ${verification.total} 个，周期内核验 ${verification.fresh} 个，逾期 ${verification.overdue} 个，尚未核验 ${verification.unverified} 个。缺少详情链接 ${verification.missing_detail_links} 个，无法通过详情页核验；未匹配名称尚无监控来源。核验时间不代表官网发布时间；采集耗时、来源冷却和升级确认可能增加发现延迟。统计于 ${formatDate(verification.checked_at)}`;
    const healthNames = {healthy:'正常', degraded:'降级', blocked:'受限', cooldown:'冷却', disabled:'停用', half_open:'恢复探测', unknown:'未知'};
    $('#tw-verification-sources').innerHTML = verification.sources.length ? verification.sources.map(row=>`<tr><td>${escapeHtml(SOURCE_NAMES[row.source]||row.source)}</td><td>${escapeHtml(healthNames[row.health_status]||row.health_status)}${row.cooldown_until ? `<small class="table-sub">冷却至 ${formatDate(row.cooldown_until)}</small>` : ''}</td><td>${row.fresh} / ${row.total}</td><td><span class="badge ${row.overdue ? 'pending' : 'meta'}">${row.overdue}</span></td><td><span class="badge ${row.unverified ? 'pending' : 'meta'}">${row.unverified}</span></td></tr>`).join('') : '<tr><td colspan="5" class="empty-state">暂无活跃来源绑定</td></tr>';
  }
  $('#tw-meta').textContent = `共 ${page.total} 个条目，当前显示 ${page.total ? page.offset + 1 : 0}–${page.offset + entries.length}；全名单 ${summary.entries} 个`;
  $('#tw-prev').disabled = page.offset === 0;
  $('#tw-next').disabled = page.offset + entries.length >= page.total;
  $('#tw-page').textContent = `第 ${Math.floor(page.offset / page.limit) + 1} 页`;
  $('#tw-table').innerHTML = entries.length ? entries.map(entry=>{
    const alias = (entry.aliases||[]).length ? `<small class="table-sub" title="${escapeHtml(entry.aliases.join('、'))}">另 ${entry.aliases.length} 种写法</small>` : '';
    const cells = entry.matches.length ? entry.matches.map(m=>{
      const dead = m.is_active ? '' : ' <span class="badge dead">已下架</span>';
      const fuzzy = m.match_type === 'fuzzy' ? ' <span class="badge meta">模糊</span>' : '';
      const checked = !m.detail_url ? '缺少详情链接，无法通过详情页核验' : (m.last_checked_at ? `最近核验 ${formatDate(m.last_checked_at)}` : '等待详情核验');
      const freshness = m.is_active && m.verification_status === 'overdue' ? ' <span class="badge pending">核验逾期</span>' : '';
      return `<div class="tw-match"><span class="badge source">${escapeHtml(SOURCE_NAMES[m.source]||m.source)}</span> <strong>${escapeHtml(m.name)}</strong> <span class="version-change">${escapeHtml(m.version_claimed||'版本未知')}</span>${dead}${fuzzy}${freshness}<small class="table-sub">${escapeHtml(checked)}</small></div>`;
    }).join('') : '<span class="badge pending">未匹配到目录条目</span>';
    const recent = entry.last_update_at
      ? `<span class="version-change">${escapeHtml(entry.last_old_version||'未知')} → ${escapeHtml(entry.last_new_version||'未知')}</span><small class="table-sub">${escapeHtml(SOURCE_NAMES[entry.last_update_source]||entry.last_update_source||'')} · ${formatDate(entry.last_update_at)}</small>`
      : '<span class="muted">暂无已确认版本更新</span>';
    return `<tr><td><strong>${escapeHtml(entry.name)}</strong>${alias}</td><td>${cells}</td><td>${recent}</td><td><button type="button" class="row-action" data-action="tw-delete" data-id="${entry.id}" title="移除该条目">×</button></td></tr>`;
  }).join('') : '<tr><td colspan="4" class="empty-state">当前筛选下没有条目</td></tr>';
  const updates = state.twUpdates;
  $('#tw-updates-meta').textContent = `共 ${updates.total} 条已确认版本更新，当前显示 ${updates.total ? updates.offset + 1 : 0}–${updates.offset + updates.items.length}`;
  $('#tw-updates-page').textContent = `第 ${Math.floor(updates.offset / (updates.limit || 20)) + 1} 页`;
  $('#tw-updates-prev').disabled = updates.offset === 0;
  $('#tw-updates-next').disabled = updates.offset + updates.items.length >= updates.total;
  $('#tw-updates-table').innerHTML = updates.items.length ? updates.items.map(row=>`<tr><td><strong>${escapeHtml(row.name)}</strong></td><td><span class="badge source">${escapeHtml(SOURCE_NAMES[row.source]||row.source)}</span></td><td><span class="version-change">${escapeHtml(row.old_version||'未知')} → ${escapeHtml(row.new_version||'未知')}</span></td><td>${formatDate(row.created_at)}</td></tr>`).join('') : '<tr><td colspan="4" class="empty-state">暂无已确认版本更新；首次核验只建立基线，版本升级确认后会显示在这里。</td></tr>';
  $('#tw-unmatched').innerHTML = state.twUnmatched.length ? state.twUnmatched.map(row=>`<tr><td><strong>${escapeHtml(row.name)}</strong></td><td><span class="badge meta">${escapeHtml(row.reason||'商店目录中未收录')}</span></td></tr>`).join('') : '<tr><td colspan="2" class="empty-state">全部名称都已匹配到目录条目</td></tr>';
  applyRoleVisibility();
}

async function deleteTargetedEntry(id){
  const ok = await confirmDialog({title:'移除定向条目', message:'移除后该软件的版本变化不再进入定向更新事件流；重新导入名单可恢复。', confirmText:'移除', danger:true});
  if(!ok)return;
  try{ await api(`/targeted-watch/entries/${id}`, {method:'DELETE'}); toast('条目已移除','','success'); state.twOffset=0; state.twUpdatesOffset=0; await loadTargetedWatch(); }
  catch(e){ toast('操作失败', e.message, 'error'); }
}
async function submitTargetedImport(event){
  if(isCancelDialogSubmit(event))return;
  event.preventDefault();
  const names = String($('#tw-import-names').value||'').split(/\r?\n/).map(s=>s.trim()).filter(Boolean);
  if(!names.length){ toast('请先粘贴名单','每行一个软件名称','error'); return; }
  const btn = $('#tw-import-form').querySelector('[type="submit"]'); setLoading(btn,true);
  try{
    const report = await api('/targeted-watch/import', {method:'POST', body:JSON.stringify({names})});
    const unmatchedText = report.unmatched.length
      ? `<details open><summary>未匹配 ${report.unmatched.length} 个</summary>${report.unmatched.map(u=>`<div>${escapeHtml(u.name)} <small>${escapeHtml(u.reason||'')}</small></div>`).join('')}</details>`
      : '<div class="readiness-item"><span class="readiness-icon ok">✓</span><div><strong>全部匹配</strong></div></div>';
    $('#tw-import-result').innerHTML = `<div class="mini-metrics" style="margin:12px 0"><div class="mini-metric"><span>新条目</span><strong>${report.imported}</strong></div><div class="mini-metric"><span>合并写法</span><strong>${report.merged}</strong></div><div class="mini-metric"><span>匹配条目</span><strong>${report.matched_names}</strong></div><div class="mini-metric"><span>绑定</span><strong>${report.bindings}</strong></div></div>${unmatchedText}`;
    toast('名单已导入', `新增 ${report.imported} · 绑定 ${report.bindings} · 未匹配 ${report.unmatched.length}`, 'success');
    loadTargetedWatch().catch(()=>{});
  }catch(e){ toast('导入失败', e.message, 'error'); }
  finally{ setLoading(btn,false); }
}

// Keep the native selects as the single source of truth for queries and mobile controls.
function installFilterTabs(select) {
  const tabs = document.createElement('div');
  tabs.className = 'filter-tabs';
  tabs.setAttribute('role', 'group');
  tabs.setAttribute('aria-label', select.getAttribute('aria-label'));
  for (const option of select.options) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = option.text;
    button.value = option.value;
    button.onclick = () => {
      if (select.value === button.value) return;
      select.value = button.value;
      select.dispatchEvent(new Event('change', {bubbles:true}));
    };
    tabs.append(button);
  }
  const sync = () => {
    for (const button of tabs.children) button.setAttribute('aria-pressed', String(button.value === select.value));
  };
  select.before(tabs);
  select.addEventListener('change', sync);
  select.syncTabs = sync;
  sync();
}

// Rows keep their original controls, click handlers and column order when the layout stacks.
function prepareResponsiveRows(body) {
  const headings = Array.from(body.closest('table').tHead.rows[0].cells, cell => cell.textContent.trim());
  const labelRows = () => {
    for (const row of body.rows) {
      if (row.cells.length !== headings.length) continue;
      row.classList.add('record');
      headings.forEach((heading, index) => { row.cells[index].dataset.label = heading; });
      if (row.matches('.clickable,[data-heat-name]')) row.tabIndex = 0;
    }
  };
  new MutationObserver(labelRows).observe(body, {childList: true});
  body.addEventListener('keydown', event => {
    if (event.key === 'Enter' && event.target.matches('tr.record[tabindex]')) event.target.click();
  });
  labelRows();
}

function wireEvents(){
  for (const input of [$('#yingyongbao-file'), $('#yingyongbao-discovery-file')]) {
    input.addEventListener('change', () => {
      if (input.files.length) $('.import-notes').open = true;
    });
  }
  installFilterTabs($('#tasks-status'));
  installFilterTabs($('#events-type'));
  for (const body of $$('.page table > tbody[id]')) {
    const head = body.closest('table').tHead;
    if (head?.rows.length === 1) prepareResponsiveRows(body);
  }
  $('#search-source-type').addEventListener('change', event => {
    if (['json','html'].includes(event.target.value)) $('.parser-options').open = true;
  });
  document.addEventListener('click', event => { void handleDelegatedAction(event); });
  document.addEventListener('click', event => {
    const row = event.target.closest('tr[data-heat-name]');
    if (row) void openHeatTrace(row.dataset.heatName);
  });
  $$('[data-page]').forEach(el=>el.addEventListener('click',()=>setPage(el.dataset.page)));
  // nav-item already bound via [data-page]
  if (window.ResizeObserver) {
    const observer = new ResizeObserver(() => {
      if (trendChart && $('#trend-chart').clientWidth > 0) trendChart.resize();
    });
    observer.observe($('#trend-chart'));
  }
  const sidebarMobileMq = matchMedia('(max-width: 880px)');
  const menu = $('#mobile-menu');
  function syncSidebar() {
    const expanded = sidebarMobileMq.matches ? document.body.classList.contains('sidebar-open')
      : !document.body.classList.contains('sidebar-collapsed');
    menu.setAttribute('aria-expanded', String(expanded));
    menu.setAttribute('aria-label', expanded ? '收起菜单' : '打开菜单');
    $('#sidebar').inert = !expanded;
  }
  function toggleSidebar() {
    if (sidebarMobileMq.matches) {
      if (document.body.classList.contains('sidebar-open')) return closeMobileMenu();
      document.body.classList.add('sidebar-open');
      $('.main-column').inert = true;
      syncSidebar();
      $('.nav-item.is-active')?.focus();
    } else {
      document.body.classList.toggle('sidebar-collapsed');
      syncSidebar();
      if ($('#sidebar').inert) menu.focus();
    }
  }
  syncSidebar();
  menu.addEventListener('click', toggleSidebar);
  $('#nav-collapse').addEventListener('click', toggleSidebar);
  $('#sidebar-backdrop').addEventListener('click', closeMobileMenu);
  sidebarMobileMq.addEventListener('change', () => {
    closeMobileMenu();
    document.body.classList.remove('sidebar-collapsed');
    syncSidebar();
  });
  // 主题三态：浅色 / 跟随系统 / 深色（macOS 分段控件）
  const systemDark = matchMedia('(prefers-color-scheme: dark)');
  systemDark.addEventListener('change', () => { if (themeMode === 'system') applyThemeMode('system'); });
  $$('#theme-seg [data-theme-option]').forEach(button => button.addEventListener('click', () => {
    themeMode = button.dataset.themeOption;
    applyThemeMode(themeMode);
    try { localStorage.setItem('radar-theme', themeMode); } catch { /* 隐私模式忽略 */ }
  }));
  // 顶栏时钟：每秒更新，仅重绘文本节点
  const clock = $('#topbar-clock');
  if (clock) {
    const tickClock = () => { clock.textContent = new Date().toLocaleTimeString('zh-CN', { hour12: false }); };
    tickClock(); setInterval(tickClock, 1000);
  }
  $('#user-menu-button').addEventListener('click',()=>$('#user-menu').hidden=!$('#user-menu').hidden);
  document.addEventListener('click',event=>{if(!event.target.closest('.user-menu-wrap'))$('#user-menu').hidden=true;if(!event.target.closest('.global-search'))$('#search-results').hidden=true;});
  document.addEventListener('error',event=>{if(event.target.matches?.('.software-icon img'))event.target.remove();},true);
  const logout=async()=>{try{await api('/auth/logout',{method:'POST'});}finally{location.replace(appUrl('/login'));}}; $('#logout-menu').addEventListener('click',logout);
  // event.currentTarget 在事件派发结束后即置 null，异步恢复回调必须用派发期捕获的引用。
  $('#refresh-current').addEventListener('click',event=>{const btn=event.currentTarget;setLoading(btn,true);loadPage(state.page).then(()=>toast('数据已刷新','','success')).catch(e=>toast('刷新失败',e.message,'error')).finally(()=>setLoading(btn,false));});
  $('#quick-crawl').addEventListener('click',event=>crawlAll(event.currentTarget)); $('#crawl-all').addEventListener('click',event=>crawlAll(event.currentTarget));
  $('#probe-all').addEventListener('click',event=>probeAll(event.currentTarget)); $('#source-health-filter').addEventListener('change',event=>loadSourceHealthHistory(event.target.value).catch(e=>toast('加载失败',e.message,'error')));
  $('#source-control-form').addEventListener('submit',submitSourceControl); $('#source-start-cooldown').addEventListener('click',startSourceCooldown); $('#source-half-open').addEventListener('click',()=>sourceModeAction('half-open')); $('#source-maintenance').addEventListener('click',()=>sourceModeAction('maintenance')); $('#source-disable').addEventListener('click',()=>sourceModeAction('disable')); $('#source-enable').addEventListener('click',()=>sourceModeAction('enable'));
  if (/Mac|iPhone|iPad/.test(navigator.platform)) $('.global-search kbd').textContent = '⌘ K';
  let globalSearchTimer, listSearchTimer; $('#global-search').addEventListener('input',event=>{clearTimeout(globalSearchTimer);globalSearchTimer=setTimeout(()=>globalSearch(event.target.value),250);});
  document.addEventListener('keydown',event=>{
    if((event.metaKey||event.ctrlKey)&&event.key.toLowerCase()==='k'){event.preventDefault();closeMobileMenu();$('#global-search').focus();return;}
    if(event.key==='Escape'){
      // Prefer closing an open modal/dialog before the side drawer.
      if(document.querySelector('dialog[open]')){closeOpenDialogs();return;}
      // 全局搜索下拉只能靠点击空白关闭的话，键盘用户没有任何关闭手段，
      // 且切页后会一直盖在页面顶部；Esc 优先收起它再走详情抽屉。
      if (dismissMobileNavigation()) { clearTimeout(globalSearchTimer); return; }
      const searchResults=$('#search-results');
      if(searchResults&&!searchResults.hidden){searchResults.hidden=true;return;}
      closeDetail();
    }
  });
  $('#yingyongbao-import').addEventListener('click',()=>$('#yingyongbao-file').click());
  $('#yingyongbao-file').addEventListener('change',event=>importYingyongbaoDaily(event.target.files[0]));
  $('#yingyongbao-discovery-import').addEventListener('click',()=>$('#yingyongbao-discovery-file').click());
  $('#yingyongbao-discovery-file').addEventListener('change',event=>importYingyongbaoDiscoveries(event.target.files[0]));
  ['events-query','catalog-query'].forEach(id=>{$(`#${id}`).addEventListener('input',()=>{clearTimeout(listSearchTimer);listSearchTimer=setTimeout(()=>id==='events-query'?loadEvents():loadCatalog(),300);});});
  ['events-source','events-type','events-important-only','events-range'].forEach(id=>$(`#${id}`).addEventListener('change',loadEvents)); $('#events-refresh').addEventListener('click',loadEvents); $('#candidate-refresh').addEventListener('click',()=>loadVersionCandidates().catch(e=>toast('候选加载失败',e.message,'error')));
  $('#discovery-only-new').addEventListener('click',()=>{$('#events-type').value='store_first_seen';$('#events-important-only').checked=true;loadEvents();});
  $('#events-prev').addEventListener('click',()=>{eventsOffset=Math.max(0,eventsOffset-EVENTS_PAGE_SIZE);loadEvents(true);});
  $('#events-next').addEventListener('click',()=>{eventsOffset+=EVENTS_PAGE_SIZE;loadEvents(true);});
  ['catalog-source','catalog-active','catalog-detail'].forEach(id=>$(`#${id}`).addEventListener('change',loadCatalog)); $('#catalog-refresh').addEventListener('click',loadCatalog); $('#catalog-export').addEventListener('click',exportCatalog);
  $$('[data-close-dialog]').forEach(el=>el.addEventListener('click',()=>{const d=el.closest('dialog');if(d){try{d.close('cancel');}catch{}}})); $$('[data-close-drawer]').forEach(el=>el.addEventListener('click',closeDetail));
  $('#add-channel').addEventListener('click',()=>openChannelModal()); $('#channel-type').addEventListener('change',updateChannelFields); $('#channel-replace').addEventListener('change',updateChannelFields);
  $('#channel-form').addEventListener('submit',submitChannel); $('#add-rule').addEventListener('click',()=>openRuleModal()); $('#rule-form').addEventListener('submit',submitRule);
  $('#email-report-save').addEventListener('click',saveEmailReport); $('#email-report-test').addEventListener('click',testEmailReport); $('#email-report-send-now').addEventListener('click',sendEmailReportNow);
  // 用户改动邮件报表表单即视为“有未保存编辑”，自动刷新不再回填覆盖（renderEmailReport 中判断）
  $('#email-report-card').addEventListener('input',()=>{state.emailReportFormDirty=true;});
  $('#email-report-card').addEventListener('change',()=>{state.emailReportFormDirty=true;});
  $('#add-user').addEventListener('click',()=>openUserModal()); $('#user-form').addEventListener('submit',submitUser);
  // 分页点击先记下点击前的页：加载失败必须回滚，否则 offset 停在失败页，
  // 页码标签失真且重试「下一页」会直接跳过该页（与软件动态页同款语义）。
  $('#audit-prev').addEventListener('click',()=>{const prev=auditOffset;auditOffset=Math.max(0,auditOffset-AUDIT_PAGE_SIZE);loadAudits().catch(e=>{auditOffset=prev;toast('加载失败',e.message,'error');});});
  $('#audit-next').addEventListener('click',()=>{const prev=auditOffset;auditOffset+=AUDIT_PAGE_SIZE;loadAudits().catch(e=>{auditOffset=prev;toast('加载失败',e.message,'error');});});
  $('#audit-cleanup').addEventListener('click',cleanupAuditLogs);
  $('#add-api-key').addEventListener('click',()=>{$('#api-key-form').reset();$('#api-key-modal').showModal();}); $('#api-key-form').addEventListener('submit',submitApiKey);
  $('#open-api-console-key').addEventListener('click',()=>{$('#api-key-form').reset();$('#api-key-modal').showModal();});
  $('#apiconsole-refresh').addEventListener('click',()=>loadApiConsole().catch(e=>toast('加载失败',e.message,'error'))); $('#apilogs-refresh').addEventListener('click',()=>loadApiConsole().catch(e=>toast('加载失败',e.message,'error')));
  ['apilogs-key','apilogs-status','apilogs-window','apilogs-since','apilogs-until','apilogs-exact-status','apilogs-slow'].forEach(id=>$(`#${id}`).addEventListener('change',()=>{state.apiLogsOffset=0;loadApiConsole().catch(e=>toast('加载失败',e.message,'error'));}));
  $('#apilogs-request-id').addEventListener('change',()=>{state.apiLogsOffset=0;loadApiConsole().catch(e=>toast('加载失败',e.message,'error'));});
  $('#secret-modal').addEventListener('close',()=>{$('#secret-value').textContent='';});
  $('#api-key-edit-form').addEventListener('submit',saveApiKeyEditor);
  $('#api-log-policy-form').addEventListener('submit',saveApiLogPolicy);
  $('#api-log-cleanup').addEventListener('click',cleanupApiLogs);
  $('#apilogs-clear-filtered').addEventListener('click',()=>manualCleanupApiLogs());
  $('#apilogs-table').addEventListener('click',event=>{
    const button=event.target.closest('[data-api-log-id]');
    if(button && !button.disabled) { event.preventDefault(); void manualCleanupApiLogs(button.dataset.apiLogId); }
  });
  $('#apilogs-export').addEventListener('click',exportApiLogs);
  $('#apilogs-path').addEventListener('input',()=>{clearTimeout(listSearchTimer);listSearchTimer=setTimeout(()=>{state.apiLogsOffset=0;loadApiConsole().catch(e=>toast('加载失败',e.message,'error'));},300);});
  $('#apilogs-prev').addEventListener('click',()=>{const prev=state.apiLogsOffset;state.apiLogsOffset=Math.max(0,state.apiLogsOffset-state.apiLogsLimit);loadApiConsole().catch(e=>{state.apiLogsOffset=prev;toast('加载失败',e.message,'error');});});
  $('#apilogs-next').addEventListener('click',()=>{const prev=state.apiLogsOffset;state.apiLogsOffset+=state.apiLogsLimit;loadApiConsole().catch(e=>{state.apiLogsOffset=prev;toast('加载失败',e.message,'error');});});
  $('#tw-import').addEventListener('click',()=>{$('#tw-import-names').value='';$('#tw-import-result').innerHTML='';$('#tw-import-modal').showModal();});
  $('#tw-import-form').addEventListener('submit',submitTargetedImport);
  $('#tw-refresh').addEventListener('click',()=>loadTargetedWatch().catch(e=>toast('加载失败',e.message,'error')));
  $('#tw-filter').addEventListener('change',()=>{state.twOffset=0;loadTargetedWatch().catch(e=>toast('加载失败',e.message,'error'));});
  for (const [id, key, step] of [['tw-prev','twOffset',-50],['tw-next','twOffset',50],['tw-updates-prev','twUpdatesOffset',-20],['tw-updates-next','twUpdatesOffset',20]]) {
    $('#'+id).addEventListener('click',()=>{const prev=state[key];state[key]=Math.max(0,state[key]+step);loadTargetedWatch().catch(e=>{state[key]=prev;toast('加载失败',e.message,'error');});});
  }
  $('#change-password').addEventListener('click',()=>{$('#password-form').reset();$('#password-modal').showModal();}); $('#password-form').addEventListener('submit',submitPassword);
  $$('[data-close-secret]').forEach(el=>el.addEventListener('click',()=>$('#secret-modal').close())); $('#copy-secret').addEventListener('click',()=>navigator.clipboard.writeText($('#secret-value').textContent).then(()=>toast('已复制','','success')).catch(e=>toast('复制失败',e.message,'error')));
  $('#test-env-notifications').addEventListener('click',async event=>{const btn=event.currentTarget;setLoading(btn,true);try{const result=await api('/notifications/test-environment',{method:'POST'});toast('环境通知测试完成',JSON.stringify(result),'success');}catch(e){toast('测试失败',e.message,'error');}finally{setLoading(btn,false);}});
  $('#add-library-item').addEventListener('click',()=>openLibraryModal()); $('#library-item-form').addEventListener('submit',submitLibraryItem);
  ['library-status','library-enabled'].forEach(id=>$(`#${id}`).addEventListener('change',()=>{state.libraryOffset=0;loadLibrary();})); $('#library-refresh').addEventListener('click',loadLibrary); $('#library-prev').addEventListener('click',()=>{const prev=state.libraryOffset;state.libraryOffset=Math.max(0,state.libraryOffset-state.libraryLimit);loadLibrary().catch(e=>{state.libraryOffset=prev;toast('加载失败',e.message,'error');});}); $('#library-next').addEventListener('click',()=>{const prev=state.libraryOffset;state.libraryOffset+=state.libraryLimit;loadLibrary().catch(e=>{state.libraryOffset=prev;toast('加载失败',e.message,'error');});});
  $('#library-query').addEventListener('input',()=>{clearTimeout(listSearchTimer);listSearchTimer=setTimeout(()=>{state.libraryOffset=0;loadLibrary();},300);});
  $('#check-all-library').addEventListener('click',async event=>{const btn=event.currentTarget;setLoading(btn,true);try{const r=await api('/library/check-all',{method:'POST'});toast('全库检查已排队',`批量任务 ${r.task_id.slice(0,8)}`,'success');setPage('tasks');}catch(e){toast('操作失败',e.message,'error');}finally{setLoading(btn,false);}});
  $('#export-library').addEventListener('click',()=>location.assign(appUrl('/api/v1/library/export.csv')));
  $('#open-import-modal').addEventListener('click',()=>{$('#import-form').reset();$('#import-modal').showModal();}); $('#import-form').addEventListener('submit',submitImport); $('#imports-refresh').addEventListener('click',loadImports); $('#imports-hidden').addEventListener('change',()=>{state.historyOffsets.imports=0;loadImports();}); $('#notifications-hidden').addEventListener('change',()=>{state.historyOffsets.notifications=0;loadNotificationsPage();}); $('#email-report-hidden').addEventListener('change',()=>{state.historyOffsets.email=0;loadEmailReport();});
  // 拖放区文案承诺「选择或拖入文件」：必须接收拖入文件并 preventDefault，
  // 否则浏览器按默认行为直接打开被拖入的本地文件，把用户带离管理后台。
  const importDrop=$('#import-drop');
  if(importDrop){
    const importFile=importDrop.querySelector('input[type=file]');
    ['dragenter','dragover'].forEach(type=>importDrop.addEventListener(type,event=>{event.preventDefault();importDrop.classList.add('dragover');}));
    importDrop.addEventListener('dragleave',()=>importDrop.classList.remove('dragover'));
    importDrop.addEventListener('drop',event=>{
      event.preventDefault(); importDrop.classList.remove('dragover');
      const files=event.dataTransfer?.files;
      if(files&&files.length)importFile.files=files;
    });
  }
  $('#version-search-form').addEventListener('submit',submitVersionSearch);
  const refreshTasks = () => loadTasks().catch(error => toast('加载失败', error.message, 'error'));
  for (const id of ['tasks-type','tasks-status','tasks-include-hidden']) {
    $('#' + id).addEventListener('change', () => { tasksOffset = 0; refreshTasks(); });
  }
  $('#tasks-refresh').addEventListener('click', refreshTasks);
  $('#tasks-prev').addEventListener('click',()=>{const prev=tasksOffset;tasksOffset=Math.max(0,tasksOffset-TASKS_PAGE_SIZE);loadTasks().catch(e=>{tasksOffset=prev;toast('加载失败',e.message,'error');});}); $('#tasks-next').addEventListener('click',()=>{const prev=tasksOffset;tasksOffset+=TASKS_PAGE_SIZE;loadTasks().catch(e=>{tasksOffset=prev;toast('加载失败',e.message,'error');});});
  $('#quality-refresh').addEventListener('click',loadQuality); $('#review-hidden').addEventListener('change',()=>{state.historyOffsets.review=0;loadQuality();}); $('#artifact-hidden').addEventListener('change',()=>{state.historyOffsets.artifact=0;loadQuality();}); $('#review-status').addEventListener('change',()=>{state.historyOffsets.review=0;loadQuality();}); $('#artifact-status').addEventListener('change',()=>{state.historyOffsets.artifact=0;loadQuality();}); $('#open-artifact-form').addEventListener('click',()=>openArtifactModal()); $('#artifact-form').addEventListener('submit',submitArtifact); $$('[data-close-review]').forEach(el=>el.addEventListener('click',()=>$('#review-modal').close())); $('#review-approve').addEventListener('click',()=>decideReview('approve')); $('#review-reject').addEventListener('click',()=>decideReview('reject')); $('#review-ignore').addEventListener('click',()=>decideReview('ignore'));
  $('#monitoring-refresh').addEventListener('click',event=>{const btn=event.currentTarget;setLoading(btn,true);loadMonitoring().then(()=>toast('运行状态已刷新','','success')).catch(e=>toast('刷新失败',e.message,'error')).finally(()=>setLoading(btn,false));}); $('#monitoring-window').addEventListener('change',loadMonitoring); $('#monitoring-refresh-rate').addEventListener('change',configureMonitoringTimer); $('#copy-diagnostics').addEventListener('click',()=>copyRuntimeDiagnostics().catch(e=>toast('复制失败',e.message,'error')));
  $('#heat-refresh').addEventListener('click',()=>loadHeat().catch(e=>toast('加载失败',e.message,'error')));
  $('#heat-export').addEventListener('click',()=>exportHeatExcel());
  $('#heat-sort').addEventListener('change',renderHeat);
  $('#heat-order').addEventListener('change',renderHeat);
  $('#heat-run').addEventListener('click',event=>triggerHeatRun(event.currentTarget));
  $('#heat-save-settings').addEventListener('click',()=>saveHeatSettings().catch(e=>toast('保存失败',e.message,'error')));
  $('#open-api-docs').addEventListener('click',()=>location.assign(appUrl('/docs')));
  $('#copy-health-url').addEventListener('click',()=>navigator.clipboard.writeText(`${location.origin}${APP_ROOT}/api/v1/health`).then(()=>toast('健康检查地址已复制','','success')).catch(e=>toast('复制失败',e.message,'error')));
}

async function submitChannel(event){
  if(isCancelDialogSubmit(event))return; event.preventDefault();
  const form=event.currentTarget, fd=new FormData(form), id=form.dataset.id;
  const body={name:fd.get('name'),is_enabled:form.elements.is_enabled.checked};
  if(!id) body.channel_type=$('#channel-type').value;
  if(!id || $('#channel-replace').checked){
    body.config={};
    for(const [key,value] of fd.entries()) if(!['name','channel_type','is_enabled'].includes(key)) body.config[key]=value;
  }
  const submitBtn=form.querySelector('[type="submit"]'); setLoading(submitBtn,true);
  try{await api(id?`/channels/${encodeURIComponent(id)}`:'/channels',{method:id?'PATCH':'POST',body:JSON.stringify(body)});$('#channel-modal').close();toast('通知渠道已保存','','success');await loadNotificationsPage();}catch(e){toast('保存失败',e.message,'error');}finally{setLoading(submitBtn,false);}
}
async function submitRule(event){if(isCancelDialogSubmit(event))return;event.preventDefault();const form=event.currentTarget;const fd=new FormData(form);const id=fd.get('id');const submitBtn=form.querySelector('[type="submit"]');setLoading(submitBtn,true);const split=value=>String(value||'').split(/[,，]/).map(s=>s.trim()).filter(Boolean);const body={name:fd.get('name'),is_enabled:fd.get('is_enabled')==='on',event_types:fd.getAll('event_types'),sources:fd.getAll('sources'),keywords:split(fd.get('keywords')),categories:split(fd.get('categories')),channel_ids:fd.getAll('channel_ids')};try{await api(id?`/watch-rules/${id}`:'/watch-rules',{method:id?'PATCH':'POST',body:JSON.stringify(body)});$('#rule-modal').close();toast('订阅规则已保存','','success');loadNotificationsPage();}catch(e){toast('保存失败',e.message,'error');}finally{setLoading(submitBtn,false);}}
async function submitUser(event){
  if(isCancelDialogSubmit(event))return; event.preventDefault();
  const form=event.currentTarget, fd=new FormData(form), id=form.dataset.id;
  const body={display_name:fd.get('display_name')};
  if(fd.has('role')) body.role=fd.get('role');
  if(!id) body.email=fd.get('email');
  if(fd.get('password')) body.password=fd.get('password');
  if(id && !form.elements.is_active.disabled){
    body.is_active=form.elements.is_active.checked;
    const member=state.team.find(user=>user.id===id);
    const effects=[];
    if(member?.is_active && !body.is_active) effects.push('该成员将退出登录，其 API Key 和关联订阅将停用；重新启用成员不会自动启用它们。');
    const ranks={viewer:0,admin:1,owner:2};
    if(member && body.role && ranks[body.role]>ranks[member.role]) effects.push('提升角色会使该成员现有的完全访问 API Key 永久失效，并停用相关订阅；如需继续使用，请创建新 Key。');
    if(effects.length){
      const ok=await confirmDialog({title:'确认修改成员权限',message:effects.join(' '),confirmText:'确认修改',danger:true});
      if(!ok)return;
    }
  }
  const submitBtn=form.querySelector('[type="submit"]');setLoading(submitBtn,true);
  try{await api(id?`/team/${encodeURIComponent(id)}`:'/team',{method:id?'PATCH':'POST',body:JSON.stringify(body)});$('#user-modal').close();toast('成员已保存','','success');await loadTeam();}catch(e){toast('保存失败',e.message,'error');}finally{setLoading(submitBtn,false);}
}
async function submitApiKey(event){if(isCancelDialogSubmit(event))return;event.preventDefault();const form=event.currentTarget;const fd=new FormData(form);const submitBtn=form.querySelector('[type="submit"]');setLoading(submitBtn,true);const body={name:fd.get('name'),description:fd.get('description')||null,rate_limit_per_hour:fd.get('rate_limit_per_hour')?Number(fd.get('rate_limit_per_hour')):null,scope:fd.get('scope')||'catalog:read',expires_in_days:fd.get('expires_in_days')?Number(fd.get('expires_in_days')):null};try{const data=await api('/api-keys',{method:'POST',body:JSON.stringify(body)});$('#api-key-modal').close();$('#secret-value').textContent=data.key;$('#secret-modal').showModal();loadPage(state.page);}catch(e){toast('创建失败',e.message,'error');}finally{setLoading(submitBtn,false);}}
async function submitPassword(event){if(isCancelDialogSubmit(event))return;event.preventDefault();const form=event.currentTarget;const fd=new FormData(form);if(fd.get('new_password')!==fd.get('confirm_password')){toast('密码不一致','两次输入的新密码必须一致','error');return;}const submitBtn=form.querySelector('[type="submit"]');setLoading(submitBtn,true);try{await api('/auth/change-password',{method:'POST',body:JSON.stringify({current_password:fd.get('current_password'),new_password:fd.get('new_password')})});$('#password-modal').close();form.reset();toast('密码已更新','下次登录请使用新密码','success');}catch(e){toast('修改失败',e.message,'error');}finally{setLoading(submitBtn,false);}}

async function refreshCatalogSources(){
  if(state.readySources!==true){
    state.readySources=true;
    try{
      const data=await api('/sources');
      const store=data.store||[];
      for(const source of (data.extended||store)) {
        SOURCE_NAMES[source.key]=source.name;
        SOURCE_SHORT[source.key]=source.short||source.name;
      }
      for(const id of ['events-source','catalog-source','source-health-filter']){
        const sel=$(`#${id}`); if(!sel) continue;
        const prev=sel.value;
        // source-health 接口只支持单一来源（/source-health/{source}/…），
        // 空值会打出 /source-health//samples 404，因此不提供「全部来源」选项。
        const emptyOption=id==='source-health-filter'?'':'<option value="">全部来源</option>';
        sel.innerHTML=emptyOption+store.map(s=>`<option value="${s.key}">${escapeHtml(s.name)}</option>`).join('');
        if(prev) sel.value=prev;
        if(id==='source-health-filter'&&state.selectedHealthSource) sel.value=state.selectedHealthSource;
      }
      const exampleSource=$('#api-example-source');
      if(exampleSource) exampleSource.innerHTML='<option value="all">全部三个来源</option>'+store.map(s=>`<option value="${escapeHtml(s.key)}">${escapeHtml(s.name)}</option>`).join('');
      const grid=$('#rule-sources-grid');
      if(grid){ grid.innerHTML=(data.extended||[]).map(s=>`<label><input type="checkbox" name="sources" value="${s.key}"> ${escapeHtml(s.short||s.name)}</label>`).join(''); }
    }catch(error){ console.warn('catalog sources refresh failed',error); }
  }
}

async function init(){
  themeMode = localStorage.getItem('radar-theme') || 'light';
  if (!['light', 'system', 'dark'].includes(themeMode)) themeMode = 'light';
  applyThemeMode(themeMode);
  wireEvents();
  window.addEventListener('hashchange', () => {
    const page = (location.hash || '#overview').slice(1) || 'overview';
    if (page && page !== state.page) setPage(page, false);
  });
  try{await loadMe();applyRoleVisibility();await refreshCatalogSources();const params=new URLSearchParams(location.search);const page=params.get('page')||location.hash.slice(1)||'overview';setPage(page,false);const reviewId=params.get('review');if(page==='quality'&&reviewId){await loadQuality();await openReview(reviewId);}}catch(error){console.error(error);}
  void loadCollectionMonitor();
  setInterval(() => { if (document.visibilityState === 'visible') void loadCollectionMonitor(); }, 15000);
  setInterval(()=>{if(document.visibilityState!=='visible')return;if(state.page==='events'){void loadDiscoveryStatus();return;}if(['overview','notifications','sources','apiconsole','targeted'].includes(state.page))loadPage(state.page).catch(()=>{});},60000);
}

init();

function renderApiGovernance(o){
  const errorRate=o.requests_24h?`${(o.errors_24h/o.requests_24h*100).toFixed(1)}%`:'—';
  $('#apiconsole-health').innerHTML=[['24h 错误 / 错误率',`${o.errors_24h} / ${errorRate}`],['24h 限流拒绝',o.rate_limited_24h],['24h 平均耗时 / 慢请求',`${o.avg_duration_ms}ms / ${o.slow_requests_24h}`],['平台匿名请求（24h）',o.can_view_anonymous_logs?o.anonymous_24h:'仅部署所有者可见']].map(([label,value])=>`<div class="mini-metric"><span>${label}</span><strong>${escapeHtml(value)}</strong></div>`).join('');
  const retention=$('#api-log-retention');
  if(document.activeElement!==retention) retention.value=o.retention_override??'';
  retention.placeholder=`继承部署配置（${o.default_retention_days} 天）`;
  $('#api-log-storage').textContent=`当前保留 ${o.retention_days} 天 · 本工作区 ${o.total_logs} 条 · 待清理 ${o.cleanup_eligible} 条 · 最早记录 ${formatDate(o.oldest_log_at)} · 最近清理 ${formatDate(o.last_cleanup_at)} · 每批最多 ${o.cleanup_batch_size} 条。统计随日志清理变化。配额下次重置 ${formatDate(o.quota_reset_at)}。`;
}
function openApiKeyEditor(id){
  const key=state.apiKeyUsage.find(k=>k.id===id);if(!key)return;
  const form=$('#api-key-edit-form');form.reset();
  for(const [name,value] of Object.entries({key_id:id,name:key.name,description:key.description||'',scope:(key.scopes||['full'])[0],rate_limit_per_hour:key.rate_limit_override??''})) form.elements[name].value=value;
  form.dataset.originalRate=String(key.rate_limit_override??'');
  $('#api-key-edit-modal').showModal();
}
async function saveApiKeyEditor(event){
  if(isCancelDialogSubmit(event))return;event.preventDefault();
  const form=event.currentTarget,fd=new FormData(form),button=form.querySelector('[type="submit"]');
  const body={name:fd.get('name'),description:fd.get('description')||null,scope:fd.get('scope')};
  if(String(fd.get('rate_limit_per_hour'))!==form.dataset.originalRate)body.rate_limit_per_hour=fd.get('rate_limit_per_hour')?Number(fd.get('rate_limit_per_hour')):null;
  if(fd.get('expiry')!=='keep')body.expires_in_days=fd.get('expiry')==='never'?null:Number(fd.get('expiry'));
  setLoading(button,true);
  try{await api(`/api-keys/${fd.get('key_id')}`,{method:'PATCH',body:JSON.stringify(body)});$('#api-key-edit-modal').close();toast('Key 配置已保存','','success');await loadApiConsole();}catch(e){toast('保存失败',e.message,'error');}finally{setLoading(button,false);}
}
async function rotateApiKey(id){
  const ok=await confirmDialog({title:'轮换 API Key',message:'旧密钥立即失效。新密钥仅展示一次，请更新调用方配置。原有配额、有效期与订阅保持关联。',confirmText:'轮换密钥',danger:true});if(!ok)return;
  try{const result=await api(`/api-keys/${id}/rotate`,{method:'POST'});$('#secret-value').textContent=result.key;$('#secret-modal').showModal();await loadApiConsole();}catch(e){toast('轮换失败',e.message,'error');}
}
async function saveApiLogPolicy(event){
  event.preventDefault();const button=event.currentTarget.querySelector('[type="submit"]');setLoading(button,true);
  try{const days=$('#api-log-retention').value;await api('/api-governance/log-policy',{method:'PUT',body:JSON.stringify({retention_days:days?Number(days):null})});toast('日志保留策略已保存','维护服务将按此策略自动分批清理','success');await loadApiConsole();}catch(e){toast('保存失败',e.message,'error');}finally{setLoading(button,false);}
}
async function cleanupApiLogs(){
  const button=$('#api-log-cleanup');setLoading(button,true);
  try{
    const days=state.apiGovernance.retention_days;
    const preview=await api('/api-governance/log-cleanup',{method:'POST',body:JSON.stringify({older_than_days:days,dry_run:true})});
    if(!preview.matched){toast('没有需要清理的过期日志','','success');return;}
    const ok=await confirmDialog({title:'清理过期访问日志',message:`本工作区共 ${preview.matched} 条日志早于 ${formatDate(preview.cutoff)}，本次最多删除 ${preview.batch_size} 条。删除后无法恢复；匿名日志和操作审计不受影响。`,confirmText:'清理这一批',danger:true});if(!ok)return;
    const result=await api('/api-governance/log-cleanup',{method:'POST',body:JSON.stringify({older_than_days:days,cutoff:preview.cutoff,dry_run:false})});
    toast(`已清理 ${result.deleted} 条日志`,result.remaining?`还有 ${result.remaining} 条待清理，可继续操作或等待自动清理`:'过期日志已清理完毕','success');state.apiLogsOffset=0;await loadApiConsole();
  }catch(e){toast('清理失败',e.message,'error');}finally{setLoading(button,false);}
}
async function exportApiLogs(){
  const button=$('#apilogs-export');setLoading(button,true);
  try{
    const params=apiLogParams();params.set('limit','500');params.set('offset','0');
    const response=await fetch(appUrl(`/api/v1/api-governance/log-export?${params}`),{headers:{'X-CSRF-Token':state.csrf}});
    if(!response.ok)throw new Error('日志导出失败，请检查筛选条件和登录状态');
    const url=URL.createObjectURL(await response.blob()),a=document.createElement('a');a.href=url;a.download='api-request-logs.csv';document.body.appendChild(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);
    toast('日志已导出',`当前筛选共 ${response.headers.get('X-Export-Total')} 条，本次最多导出前 500 条`,'success');
  }catch(e){toast('导出失败',e.message,'error');}finally{setLoading(button,false);}
}
