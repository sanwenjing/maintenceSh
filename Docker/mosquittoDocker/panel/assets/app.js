'use strict';

/* ------------------------------------------------------------------ 基础 */
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
let CSRF = null;
let currentTab = 'overview';
let overviewTimer = null;
let logTimer = null;
let es = null;

function toast(msg, isErr = false) {
  const t = $('#toast');
  t.textContent = msg;
  t.className = 'toast ' + (isErr ? 'err' : 'ok');
  clearTimeout(t._h);
  t._h = setTimeout(() => t.classList.add('hidden'), 3200);
}

async function api(action, body, method, params) {
  let url = 'api.php?action=' + encodeURIComponent(action);
  if (params) {
    const q = new URLSearchParams(params).toString();
    if (q) url += '&' + q;
  }
  const opt = { method: method || (body ? 'POST' : 'GET'), headers: {} };
  if (body) {
    opt.headers['Content-Type'] = 'application/json';
    opt.body = JSON.stringify(body);
  }
  if (CSRF) opt.headers['X-CSRF'] = CSRF;
  const r = await fetch(url, opt);
  let j;
  try { j = await r.json(); } catch (e) { throw new Error('HTTP ' + r.status + ' 返回非 JSON'); }
  if (r.status === 401) { showLogin(); throw new Error('登录已过期，请重新登录'); }
  if (!j.ok && j.error) throw new Error(j.error);
  return j;
}

/* ------------------------------------------------------------------ 登录 */
function showLogin() {
  $('#login').classList.remove('hidden');
  $('#app').classList.add('hidden');
  stopTimers();
  // 已经要求验证码的，重新亮出来并换一张，旧图多半已被用掉
  if (!$('#captcha-box').classList.contains('hidden')) refreshCaptcha();
  $('#login-pass').focus();
}

/* 验证码：默认藏着，服务端说 need_captcha 才亮出来 */
function refreshCaptcha() {
  $('#captcha-img').src = 'api.php?action=captcha&t=' + Date.now();
}

function showCaptcha(autoFocus) {
  $('#captcha-box').classList.remove('hidden');
  refreshCaptcha();
  if (autoFocus) $('#login-captcha').focus();
}

function hideCaptcha() {
  $('#captcha-box').classList.add('hidden');
  $('#login-captcha').value = '';
}

$('#captcha-img').addEventListener('click', refreshCaptcha);

function showApp(sess) {
  $('#login').classList.add('hidden');
  $('#app').classList.remove('hidden');
  CSRF = sess.csrf;
  const b = sess.build || {};
  $('#build-info').textContent = 'v' + (b.build || '?') + ' / ' + (b.commit || '?');
  switchTab(currentTab);
}

$('#login-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  $('#login-err').textContent = '';
  const captchaVisible = !$('#captcha-box').classList.contains('hidden');
  const payload = {
    user: $('#login-user').value.trim(),
    pass: $('#login-pass').value,
    captcha: captchaVisible ? $('#login-captcha').value.trim() : '',
  };

  let res, data;
  try {
    res = await fetch('api.php?action=login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    data = await res.json();
  } catch (err) {
    $('#login-err').textContent = '网络错误：' + err.message;
    return;
  }

  if (data.ok) {
    CSRF = data.csrf;
    hideCaptcha();
    const sess = await api('session');
    showApp(sess);
    toast('登录成功');
    return;
  }

  $('#login-err').textContent = data.error || '登录失败';
  // 服务端只要说需要验证码，就立刻亮出来 —— 输错一次即触发
  if (data.need_captcha) showCaptcha(true);
});

$('#logout').addEventListener('click', async () => {
  try { await api('logout', {}); } catch (e) {}
  showLogin();
});

/* ------------------------------------------------------------------ tab */
function switchTab(name) {
  currentTab = name;
  $$('.tabs button').forEach(b => b.classList.toggle('active', b.dataset.tab === name));
  $$('.panel').forEach(p => p.classList.toggle('active', p.id === 'tab-' + name));
  stopTimers();
  if (name === 'overview') { loadOverview(); overviewTimer = setInterval(loadOverview, 5000); }
  if (name === 'clients') loadClients();
  if (name === 'roles') loadRoles();
  if (name === 'logs') { loadLogs(); loadLogSettings(); if ($('#log-auto').checked) logTimer = setInterval(loadLogs, 5000); }
}

$$('.tabs button').forEach(b => b.addEventListener('click', () => switchTab(b.dataset.tab)));

function stopTimers() {
  if (overviewTimer) { clearInterval(overviewTimer); overviewTimer = null; }
  if (logTimer) { clearInterval(logTimer); logTimer = null; }
}

/* ------------------------------------------------------------------ 概览 */
function fmtBytes(n) {
  if (!n) return '0 B';
  const u = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0, v = n;
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++; }
  return v.toFixed(v < 10 && i > 0 ? 1 : 0) + ' ' + u[i];
}

async function loadOverview() {
  try {
    const j = await api('overview');
    const up = j.ok ? 'ok' : 'bad';
    $('#status-dot').className = 'dot ' + up;
    $('#broker-version').textContent = j.version || '未连接';
    const cards = [
      ['连接客户端', j.connected, '总数 ' + j.total],
      ['订阅数', j.subscriptions, '保留消息 ' + j.retained],
      ['收到消息', j.rx_msg, '速率 ' + j.rx_rate + '/s'],
      ['发出消息', j.tx_msg, '速率 ' + j.tx_rate + '/s'],
      ['收到字节', fmtBytes(j.rx_bytes), ''],
      ['发出字节', fmtBytes(j.tx_bytes), ''],
      ['丢弃消息', j.publish_dropped, '队列满时丢弃'],
      ['运行时长', j.uptime || '—', ''],
    ];
    $('#stat-cards').innerHTML = cards.map(c =>
      `<div class="card"><div class="k">${c[0]}</div><div class="v">${c[1]}</div><div class="s">${c[2] || ''}</div></div>`
    ).join('');

    const tb = $('#online-table tbody');
    if (!j.online || !j.online.length) {
      tb.innerHTML = '<tr><td colspan="3" class="muted">当前没有在线客户端</td></tr>';
    } else {
      tb.innerHTML = j.online.map(o =>
        `<tr><td class="mono">${esc(o.username || o.clientid)}</td><td class="mono">${esc(o.ip)}</td><td class="mono muted">${esc(o.meta)}</td></tr>`
      ).join('');
    }
  } catch (e) {
    $('#status-dot').className = 'dot bad';
    $('#broker-version').textContent = '异常：' + e.message;
  }
}

function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

/* ------------------------------------------------------------------ 用户 */
let clientsCache = [];

async function loadClients() {
  try {
    const j = await api('clients');
    clientsCache = j.clients || [];
    renderClients();
  } catch (e) { toast(e.message, true); }
}

function renderClients() {
  const kw = $('#client-filter').value.trim().toLowerCase();
  const rows = clientsCache.filter(c => !kw || c.username.toLowerCase().includes(kw));
  $('#clients-count').textContent = `共 ${clientsCache.length} 个`;
  const tb = $('#clients-table tbody');
  if (!rows.length) {
    tb.innerHTML = '<tr><td colspan="7" class="muted">没有匹配的用户</td></tr>';
    return;
  }
  tb.innerHTML = rows.map(c => {
    const roles = (c.roles || []).map(r => `<span class="tag">${esc(r)}</span>`).join('') || '<span class="muted">—</span>';
    return `<tr>
      <td class="mono">${esc(c.username)}</td>
      <td class="mono muted">${esc(c.clientid) || '—'}</td>
      <td>${roles}</td>
      <td>${c.online ? '<span class="pill on">在线</span>' : '<span class="pill">离线</span>'}</td>
      <td class="mono muted">${esc(c.ip) || '—'}</td>
      <td>${c.disabled ? '<span class="pill off">禁用</span>' : '<span class="pill">正常</span>'}</td>
      <td class="ops">
        <button data-act="pass" data-u="${esc(c.username)}">改密码</button>
        <button data-act="role" data-u="${esc(c.username)}">加角色</button>
        <button data-act="${c.disabled ? 'enable' : 'disable'}" data-u="${esc(c.username)}">${c.disabled ? '启用' : '禁用'}</button>
        <button data-act="del" data-u="${esc(c.username)}" class="danger">删除</button>
      </td>
    </tr>`;
  }).join('');
}

$('#client-filter').addEventListener('input', renderClients);

$('#clients-table').addEventListener('click', async (e) => {
  const btn = e.target.closest('button[data-act]');
  if (!btn) return;
  const u = btn.dataset.u;
  const act = btn.dataset.act;
  try {
    if (act === 'pass') {
      const p = prompt(`给 ${u} 设置新密码（至少 6 位）`);
      if (!p) return;
      await api('client.password', { username: u, password: p });
      toast('密码已更新');
    } else if (act === 'role') {
      const r = prompt(`输入要绑定给 ${u} 的角色名（已存在角色：${(await api('roles')).roles.map(x => x.rolename).join(', ')}）`);
      if (!r) return;
      await api('client.addrole', { username: u, rolename: r.trim() });
      toast('角色已绑定');
    } else if (act === 'del') {
      if (!confirm(`删除用户 ${u}？该用户所有 ACL 关系一起消失。`)) return;
      await api('client.delete', { username: u });
      toast('已删除');
    } else if (act === 'enable' || act === 'disable') {
      await api('client.' + act, { username: u });
      toast(act === 'enable' ? '已启用' : '已禁用');
    }
    loadClients();
  } catch (err) { toast(err.message, true); }
});

$('#form-client-create').addEventListener('submit', async (e) => {
  e.preventDefault();
  const f = e.target;
  try {
    await api('client.create', {
      username: f.username.value.trim(),
      password: f.password.value,
      clientid: f.clientid.value.trim(),
    });
    f.reset();
    toast('用户已创建');
    loadClients();
  } catch (err) { toast(err.message, true); }
});

/* ------------------------------------------------------------------ 角色 */
async function loadRoles() {
  try {
    const j = await api('roles');
    const list = $('#roles-list');
    if (!j.roles.length) {
      list.innerHTML = '<p class="muted">还没有角色</p>';
      return;
    }
    list.innerHTML = j.roles.map(r => {
      const acl = (r.acls || []).map(a => `
        <tr>
          <td class="mono">${esc(a.acltype)}</td>
          <td class="mono">${esc(a.topic)}</td>
          <td><span class="pill ${a.access === 'allow' ? 'on' : 'off'}">${esc(a.access)}</span></td>
          <td class="muted">${a.priority}</td>
          <td><button class="danger" data-rm="${esc(r.rolename)}|${esc(a.acltype)}|${esc(a.topic)}|${esc(a.access)}">删</button></td>
        </tr>`).join('') || '<tr><td colspan="5" class="muted">没有 ACL，这个角色等于没有权限</td></tr>';
      return `<div class="box">
        <div class="toolbar">
          <h3 class="mono">${esc(r.rolename)}</h3>
          <button class="danger" data-delrole="${esc(r.rolename)}">删角色</button>
        </div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>类型</th><th>topic</th><th>动作</th><th>优先级</th><th></th></tr></thead>
            <tbody>${acl}</tbody>
          </table>
        </div>
        <form class="row-form acl-form" data-role="${esc(r.rolename)}">
          <select name="acltype">
            <option value="subscribePattern">subscribePattern</option>
            <option value="publishClientSend">publishClientSend</option>
            <option value="publishClientReceive">publishClientReceive</option>
            <option value="subscribeLiteral">subscribeLiteral</option>
            <option value="unsubscribePattern">unsubscribePattern</option>
            <option value="unsubscribeLiteral">unsubscribeLiteral</option>
          </select>
          <input name="topic" placeholder="topic 或 a/#" required>
          <select name="access"><option value="allow">allow</option><option value="deny">deny</option></select>
          <button class="primary" type="submit">加 ACL</button>
        </form>
      </div>`;
    }).join('');
  } catch (e) { toast(e.message, true); }
}

$('#roles-list').addEventListener('click', async (e) => {
  const rm = e.target.closest('button[data-rm]');
  if (rm) {
    const [role, type, topic, access] = rm.dataset.rm.split('|');
    try {
      await api('role.acl.remove', { rolename: role, acltype: type, topic, access });
      toast('ACL 已删除');
      loadRoles();
    } catch (err) { toast(err.message, true); }
    return;
  }
  const dl = e.target.closest('button[data-delrole]');
  if (dl) {
    const r = dl.dataset.delrole;
    if (!confirm(`删除角色 ${r}？绑定了它的用户会失去对应权限。`)) return;
    try {
      await api('role.delete', { rolename: r });
      toast('角色已删除');
      loadRoles();
    } catch (err) { toast(err.message, true); }
  }
});

$('#roles-list').addEventListener('submit', async (e) => {
  const form = e.target.closest('form.acl-form');
  if (!form) return;
  e.preventDefault();
  try {
    await api('role.acl.add', {
      rolename: form.dataset.role,
      acltype: form.acltype.value,
      topic: form.topic.value.trim(),
      access: form.access.value,
    });
    toast('ACL 已添加');
    loadRoles();
  } catch (err) { toast(err.message, true); }
});

$('#form-role-create').addEventListener('submit', async (e) => {
  e.preventDefault();
  try {
    await api('role.create', { rolename: e.target.rolename.value.trim() });
    e.target.reset();
    toast('角色已创建');
    loadRoles();
  } catch (err) { toast(err.message, true); }
});

/* ------------------------------------------------------------------ 调试台 */
$('#form-pub').addEventListener('submit', async (e) => {
  e.preventDefault();
  const f = e.target;
  try {
    await api('pub', {
      topic: f.topic.value.trim(),
      payload: f.payload.value,
      retain: f.retain.checked,
      qos: parseInt(f.qos.value, 10),
    });
    toast('已发送');
  } catch (err) { toast(err.message, true); }
});

$('#form-sub').addEventListener('submit', (e) => {
  e.preventDefault();
  const topic = e.target.topic.value.trim();
  if (!topic) return;
  stopSub();
  const out = $('#sub-out');
  out.textContent = '订阅 ' + topic + ' …\n';
  es = new EventSource('api.php?action=stream&topic=' + encodeURIComponent(topic));
  es.onmessage = (ev) => {
    let d;
    try { d = JSON.parse(ev.data); } catch (err) { return; }
    out.textContent += d.line + '\n';
    if (out.textContent.length > 60000) out.textContent = out.textContent.slice(-40000);
    out.scrollTop = out.scrollHeight;
  };
  es.onerror = () => {
    out.textContent += '[连接中断，浏览器会自动重连]\n';
  };
  $('#sub-btn').textContent = '重连';
  $('#sub-stop').disabled = false;
});

function stopSub() {
  if (es) { es.close(); es = null; }
  $('#sub-stop').disabled = true;
}

$('#sub-stop').addEventListener('click', () => {
  stopSub();
  $('#sub-out').textContent += '\n[已停止订阅]\n';
  $('#sub-btn').textContent = '开始';
});

/* ------------------------------------------------------------------ 日志 */
async function loadLogs() {
  try {
    const filter = $('#log-filter').value.trim();
    const j = await api('logs', null, 'GET', { filter, lines: 300 });
    const out = $('#log-out');
    out.textContent = j.lines.length ? j.lines.join('\n') : '（空）';
    out.scrollTop = out.scrollHeight;
  } catch (e) { toast(e.message, true); }
}

$('#log-refresh').addEventListener('click', loadLogs);

/* 日志写盘总开关（默认关；状态存服务端，换浏览器/刷新都一致） */
async function loadLogSettings() {
  try {
    const j = await api('settings');
    $('#log-to-disk').checked = !!j.log_to_disk;
  } catch (e) { toast(e.message, true); }
}

$('#log-to-disk').addEventListener('change', async (e) => {
  const on = e.target.checked;
  e.target.disabled = true;
  try {
    const j = await api('settings.log_to_disk', { enabled: on });
    e.target.checked = !!j.log_to_disk;
    toast(on ? '已开启日志写盘（约 2 秒内开始写入 /mosquitto/log/mosquitto.log）' : '已关闭日志写盘');
  } catch (err) {
    toast(err.message, true);
    loadLogSettings();
  } finally {
    e.target.disabled = false;
  }
});
$('#log-filter').addEventListener('keydown', e => { if (e.key === 'Enter') loadLogs(); });
$('#log-auto').addEventListener('change', () => {
  if (logTimer) { clearInterval(logTimer); logTimer = null; }
  if ($('#log-auto').checked) logTimer = setInterval(loadLogs, 5000);
});

/* ------------------------------------------------------------------ 启动 */
(async function boot() {
  try {
    const sess = await api('session');
    if (sess.logged_in) {
      showApp(sess);
    } else {
      showLogin();
      if (sess.need_captcha) showCaptcha(false);
    }
  } catch (e) {
    showLogin();
    $('#login-err').textContent = e.message;
  }
})();
