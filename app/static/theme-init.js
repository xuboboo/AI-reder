/* 首帧主题解析：在样式表绘制前把 data-theme 落到 html 上，避免明暗闪跳。
   独立外链文件以通过 CSP（script-src 'self'，不允许内联脚本）。 */
(function () {
  var mode;
  try { mode = localStorage.getItem('radar-theme'); } catch (e) { /* 隐私模式 */ }
  if (mode !== 'dark' && mode !== 'light' && mode !== 'system') mode = 'light';
  var dark = mode === 'dark' ||
    (mode === 'system' && window.matchMedia('(prefers-color-scheme: dark)').matches);
  document.documentElement.dataset.theme = dark ? 'dark' : 'light';
  var meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute('content', dark ? '#101010' : '#f5f5f5');
})();

// Match the server's Beijing calendar, including tabs left open over New Year.
document.addEventListener('DOMContentLoaded', () => {
  const year = document.querySelector('[data-copyright-year]');
  if (!year) return;
  const offset = 8 * 60 * 60 * 1000;
  let timer;
  function syncYear() {
    clearTimeout(timer);
    const local = new Date(Date.now() + offset);
    year.textContent = String(local.getUTCFullYear());
    const midnight = local.setUTCHours(24, 0, 0, 0) - offset;
    timer = setTimeout(syncYear, Math.max(1000, midnight - Date.now()));
  }
  syncYear();
  window.addEventListener('pageshow', syncYear);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) syncYear();
  });
});
