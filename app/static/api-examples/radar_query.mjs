// Node.js 18+. One-page query; use resume_cursor to continue after processing.
const base = process.env.RADAR_BASE || 'http://127.0.0.1:8000/soft';
const key = process.env.RADAR_API_KEY;
const [mode = 'targeted-current', source = 'all'] = process.argv.slice(2);
if (!key) throw new Error('Set RADAR_API_KEY first');
if (!['all', 'tencent', 'qihoo360', 'lenovo'].includes(source)) throw new Error('Invalid source');
if (!['targeted-current', 'targeted-updates', 'source-updates', 'discoveries', 'changes'].includes(mode)) throw new Error('Invalid mode');
if (mode === 'targeted-current' && source !== 'all') throw new Error('Source filter applies to event modes');
const path = mode === 'targeted-current' ? 'targeted/software' : mode === 'targeted-updates' ? 'targeted/updates' : 'events';
const url = new URL(`${base.replace(/\/$/, "")}/api/v1/open/${path}`);
url.searchParams.set('limit', '500');
if (mode !== 'targeted-current') {
  if (mode === 'changes') {
    url.searchParams.append('event_types', 'store_first_seen');
    url.searchParams.append('event_types', 'store_version_changed');
  } else {
    url.searchParams.set('event_type', mode === 'discoveries' ? 'store_first_seen' : 'store_version_changed');
  }
  url.searchParams.set('cursor', process.env.RADAR_CURSOR || 'start');
  if (source !== 'all') url.searchParams.set('source', source);
}
const response = await fetch(url, { headers: { 'X-API-Key': key }, signal: AbortSignal.timeout(45000) });
if (!response.ok) {
  throw new Error(`HTTP ${response.status}, request=${response.headers.get('X-Request-ID')}, Retry-After=${response.headers.get('Retry-After')}: ${await response.text()}`);
}
const body = await response.json();
console.log(JSON.stringify(body, null, 2));
