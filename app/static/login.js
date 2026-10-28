const APP_ROOT = document.querySelector('meta[name=app-root]')?.content || '';
const appUrl = path => APP_ROOT + path;
const form = document.querySelector('#login-form');
const errorBox = document.querySelector('#login-error');
const submit = form.querySelector('button[type="submit"]');
const password = form.querySelector('input[name="password"]');

const toggleBtn = document.querySelector('#toggle-password');
toggleBtn.addEventListener('click', () => {
  const visible = password.type === 'text';
  password.type = visible ? 'password' : 'text';
  toggleBtn.classList.toggle('showing', !visible);
  toggleBtn.setAttribute('aria-label', visible ? '显示密码' : '隐藏密码');
});

form.addEventListener('submit', async event => {
  event.preventDefault();
  errorBox.hidden = true;
  submit.disabled = true;
  submit.classList.add('loading');
  try {
    const response = await fetch(appUrl('/api/v1/auth/login'), {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(Object.fromEntries(new FormData(form))),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = data.detail;
      let message = '登录失败';
      if (typeof detail === 'string') message = detail;
      else if (Array.isArray(detail)) message = detail.map(item => item?.msg || JSON.stringify(item)).join('；') || message;
      else if (detail && typeof detail === 'object') message = detail.msg || JSON.stringify(detail);
      throw new Error(message);
    }
    location.replace(appUrl('/'));
  } catch (error) {
    errorBox.textContent = error.message;
    errorBox.hidden = false;
  } finally {
    submit.disabled = false;
    submit.classList.remove('loading');
  }
});
