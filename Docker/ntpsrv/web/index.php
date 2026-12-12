<?php
require __DIR__ . '/lib.php';
require_login();
$csrf  = csrf_token();
$via   = $_SESSION['via'] ?? 'password';
?>
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>NTP 时间服务</title>
<meta name="csrf" content="<?= htmlspecialchars($csrf) ?>">
<style>
  :root{--bg:#0f1720;--card:#17212b;--line:#243040;--fg:#e6edf3;--dim:#8b9bad;--ok:#3fb950;--bad:#f85149;--warn:#d29922;--accent:#2f81f7}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
  .wrap{max-width:1040px;margin:0 auto;padding:20px 16px 60px}
  .top{display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin-bottom:16px;
       padding:9px 14px;border:1px solid var(--line);border-radius:10px;background:var(--card);
       transition:background .3s,border-color .3s}
  .top .brand{font-size:13px;color:var(--dim);letter-spacing:.5px}
  .top .links{margin-left:auto;display:flex;align-items:center;white-space:nowrap}
  .top a{color:var(--dim);text-decoration:none;font-size:12px;margin-left:14px}
  .top a:hover{color:var(--accent)}
  .top .polstate{font-size:12px;font-weight:600;color:var(--ok);letter-spacing:.5px}
  /* 独立授时：整条顶栏转琥珀色，这是一眼就看得见的"时间不再可信"信号 */
  .top.standalone{background:rgba(210,153,34,.10);border-color:rgba(210,153,34,.55)}
  .top.standalone .brand{color:#e8cf94}
  .top.standalone .polstate{color:var(--warn)}

  /* ---------- 大屏 ---------- */
  .hero{position:relative;background:linear-gradient(160deg,#131d27,#0e161e);border:1px solid var(--line);
        border-radius:14px;padding:26px 30px 24px;margin-bottom:16px;display:flex;gap:24px;
        align-items:center;justify-content:space-between;flex-wrap:wrap;transition:border-color .4s,opacity .4s}
  .hero.closed{border-color:rgba(248,81,73,.55);box-shadow:0 0 0 1px rgba(248,81,73,.15) inset}
  .hero.closed .time{opacity:.55}
  .clock .time{font-family:ui-monospace,"Consolas","Roboto Mono",monospace;font-weight:700;
        font-size:clamp(64px,11.5vw,124px);line-height:.98;letter-spacing:-3px;
        font-variant-numeric:tabular-nums;color:#f0f6fc}
  .clock .colon{opacity:1;animation:blink 1s steps(1,end) infinite}
  @keyframes blink{0%,49%{opacity:1}50%,100%{opacity:.22}}
  .clock .date{font-size:15px;color:#b6c3d1;margin-top:12px;letter-spacing:.5px}
  .clock .tz{font-size:12px;color:#6b7c8f;margin-top:3px;letter-spacing:.5px}
  .lampwrap{min-width:220px;text-align:right}
  .lamp{display:inline-flex;align-items:center;gap:9px;justify-content:flex-end}
  .dot{width:11px;height:11px;border-radius:50%;background:var(--dim);box-shadow:0 0 0 0 rgba(0,0,0,0)}
  .dot.ok{background:var(--ok);animation:pulse 2.4s infinite}
  .dot.bad{background:var(--bad);animation:pulse 1.2s infinite}
  .dot.warn{background:var(--warn)}
  @keyframes pulse{0%{box-shadow:0 0 0 0 currentColor;opacity:1}70%{box-shadow:0 0 0 7px rgba(0,0,0,0);opacity:.85}100%{box-shadow:0 0 0 0 rgba(0,0,0,0)}}
  .lamp-txt{font-size:15px;font-weight:600}
  .lamp-sub{font-size:12px;color:var(--dim);margin-top:6px;line-height:1.7}
  .stale{position:absolute;top:12px;right:14px;font-size:11px;color:var(--bad);border:1px solid rgba(248,81,73,.5);
        border-radius:20px;padding:1px 9px;background:rgba(248,81,73,.1);display:none}
  .hero.closed .stale{display:inline-block}

  .card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:16px}
  .card h2{font-size:14px;margin:0 0 12px;color:var(--dim);font-weight:600;letter-spacing:.5px}
  .banner{border-radius:10px;padding:12px 14px;margin-bottom:16px;border:1px solid;font-size:14px;display:none}
  .banner.open{background:rgba(63,185,80,.08);border-color:rgba(63,185,80,.4)}
  .banner.closed{background:rgba(248,81,73,.08);border-color:rgba(248,81,73,.45)}
  .row{display:flex;gap:16px;flex-wrap:wrap}
  .kpi{flex:1 1 180px;background:#111a22;border:1px solid var(--line);border-radius:8px;padding:12px}
  .kpi .lbl{color:var(--dim);font-size:12px}
  .kpi .val{font-size:16px;margin-top:4px;word-break:break-all}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th,td{text-align:left;padding:8px 6px;border-bottom:1px solid var(--line);vertical-align:middle}
  th{color:var(--dim);font-weight:600;font-size:12px}
  tr:last-child td{border-bottom:none}
  .mono{font-family:ui-monospace,Consolas,monospace}
  .tag{display:inline-block;padding:1px 7px;border-radius:20px;font-size:11px;border:1px solid var(--line);color:var(--dim)}
  .tag.sel{color:#0d1117;background:var(--ok);border-color:var(--ok);font-weight:600}
  .tag.cand{color:var(--ok);border-color:var(--ok)}
  .tag.bad{color:var(--bad);border-color:var(--bad)}
  button{background:#22303d;color:var(--fg);border:1px solid var(--line);border-radius:6px;padding:5px 10px;font-size:12px;cursor:pointer}
  button:hover{border-color:var(--accent)}
  button.primary{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600}
  button.danger:hover{border-color:var(--bad);color:var(--bad)}
  input[type=text],input[type=number],input[type=password],textarea{background:#0d141b;border:1px solid var(--line);color:var(--fg);border-radius:6px;padding:6px 8px;font-size:13px;font-family:inherit}
  input[type=text]{min-width:200px}
  textarea{width:100%;min-height:60px}
  .formrow{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:10px}
  .msg{font-size:12px;color:var(--warn);min-height:18px;margin-top:8px}
  .hint{color:var(--dim);font-size:12px;margin-top:6px}
  .foot{color:var(--dim);font-size:12px;display:flex;gap:18px;flex-wrap:wrap}

  /* 授时策略开关 */
  .switch{position:relative;display:inline-flex;align-items:center;gap:10px;cursor:pointer;user-select:none}
  .switch .track{width:44px;height:24px;border-radius:12px;background:#2b3a4a;border:1px solid var(--line);position:relative;transition:.2s}
  .switch .knob{position:absolute;top:2px;left:2px;width:18px;height:18px;border-radius:50%;background:#8b9bad;transition:.2s}
  .switch.on .track{background:rgba(63,185,80,.25);border-color:var(--ok)}
  .switch.on .knob{left:22px;background:var(--ok)}
  .switch.off .track{background:rgba(248,81,73,.18);border-color:rgba(248,81,73,.6)}
  .switch.off .knob{background:var(--bad)}

  /* 手动校时按钮与弹窗 */
  .btn-manual{background:#22303d;border:1px solid var(--line);color:var(--fg);border-radius:6px;padding:5px 10px;font-size:12px;cursor:pointer}
  .btn-manual.on{color:var(--warn);border-color:rgba(210,153,34,.6);background:rgba(210,153,34,.1)}
  .btn-manual.pin{color:#ff9f45;border-color:rgba(255,159,69,.7);background:rgba(255,159,69,.1)}
  .btn-manual.yielded{color:var(--dim)}
  .modal{position:fixed;inset:0;background:rgba(6,10,14,.72);display:none;align-items:center;justify-content:center;z-index:50;padding:16px}
  .modal.show{display:flex}
  .modal .box{width:520px;max-width:100%;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:20px;max-height:90vh;overflow:auto}
  .modal h3{margin:0 0 4px;font-size:16px}
  .modal .sub2{color:var(--dim);font-size:12px;margin-bottom:14px}
  .tabs{display:flex;gap:6px;margin-bottom:12px}
  .tabs button{flex:1;background:#111a22;border:1px solid var(--line);color:var(--dim)}
  .tabs button.act{color:var(--fg);border-color:var(--accent);background:#16222e}
  .modal label.ck{display:flex;gap:8px;align-items:flex-start;font-size:12px;color:var(--dim);margin:12px 0;line-height:1.6}
  .modal .prev{background:#0a1017;border:1px solid var(--line);border-radius:8px;padding:10px 12px;font-size:12px;color:var(--dim);margin:10px 0}
  .modal .prev b{color:var(--fg)}
  .modal .warnbox{background:rgba(210,153,34,.08);border:1px solid rgba(210,153,34,.45);border-radius:8px;padding:10px 12px;font-size:12px;color:#e8cf94;margin:10px 0;line-height:1.7}
  .modal .actions{display:flex;gap:8px;justify-content:flex-end;margin-top:16px}
  .modal input[type=text],.modal input[type=datetime-local]{width:100%}
</style>
</head>
<body>
<div class="wrap">
  <div class="top" id="top">
    <span class="brand" id="brand">NTP 时间服务 · 上游失联即停止对外授时</span>
    <label class="switch on" id="pol-switch" onclick="togglePolicy()" title="点一下切换：严格模式 ⇄ 独立授时模式">
      <span class="track"><span class="knob"></span></span>
    </label>
    <span class="polstate" id="pol-state">严格模式</span>
    <span class="links">
      <a href="account.php">账号</a><a href="logout.php">退出</a>
    </span>
  </div>

  <?php if ($via === 'recovery'): ?>
    <div class="banner closed" style="display:block;border-color:var(--warn);background:rgba(210,153,34,.08)">
      你正在用<b style="color:var(--warn)">恢复码</b>登录。建议到 <a style="color:var(--accent)" href="account.php">账号</a> 设置一个自己的密码。
    </div>
  <?php endif; ?>

  <!-- 大屏：时间取服务器（chrony 对齐过的），不是浏览器本地时钟 -->
  <div class="hero" id="hero">
    <span class="stale">未与上游对齐</span>
    <div class="clock">
      <div class="time"><span id="hh">--</span><span class="colon">:</span><span id="mm">--</span><span class="colon">:</span><span id="ss">--</span></div>
      <div class="date" id="clk-date">连接中…</div>
      <div class="tz" id="clk-tz">&nbsp;</div>
    </div>
    <div class="lampwrap">
      <div class="lamp"><span class="dot" id="dot"></span><span class="lamp-txt" id="lamp-txt">读取状态…</span></div>
      <div class="lamp-sub" id="lamp-sub"></div>
      <button class="btn-manual" id="btn-manual" onclick="openManual()" style="display:none;margin-top:12px">手动校时</button>
    </div>
  </div>

  <div class="banner" id="pol-banner" style="display:none;border-color:rgba(210,153,34,.5);background:rgba(210,153,34,.08)">
  </div>

  <div class="banner" id="banner"></div>

  <div class="card">
    <h2>运行状态</h2>
    <div class="row">
      <div class="kpi"><div class="lbl">当前系统源</div><div class="val mono" id="k-src">-</div></div>
      <div class="kpi"><div class="lbl">最近一条上游样本</div><div class="val" id="k-age">-</div></div>
      <div class="kpi"><div class="lbl">门控阈值</div><div class="val" id="k-max">-</div></div>
      <div class="kpi"><div class="lbl">对外 stratum</div><div class="val" id="k-str">-</div></div>
    </div>
  </div>

  <div class="card">
    <h2>上游 NTP 服务器</h2>
    <table>
      <thead><tr><th>状态</th><th>地址</th><th>stratum</th><th>poll</th><th>reach</th><th>距上次样本</th><th>备注</th><th>操作</th></tr></thead>
      <tbody id="ups"><tr><td colspan="8" style="color:var(--dim)">加载中…</td></tr></tbody>
    </table>
    <div class="formrow" style="margin-top:14px">
      <input type="text" id="add-addr" placeholder="域名或 IP，例如 ntp.ntsc.ac.cn">
      <input type="number" id="add-port" value="123" style="width:90px">
      <input type="text" id="add-note" placeholder="备注（可选）" style="min-width:140px">
      <button class="primary" onclick="addUpstream()">添加上游</button>
    </div>
    <div class="hint">上游按 16 秒轮询（minpoll 4）。「强制优先」= chrony 的 prefer：实测它有副作用——该源停掉后 120 秒仍会占着 ^* 不切换，直接破坏接管能力，因此除特殊用途外不要打开。</div>
  </div>

  <div class="card">
    <h2>测试一个候选上游</h2>
    <div class="formrow">
      <input type="text" id="t-host" placeholder="域名或 IP">
      <input type="number" id="t-port" value="123" style="width:90px">
      <button onclick="testUpstream()">探测</button>
      <span class="mono" id="t-out" style="color:var(--dim)"></span>
    </div>
    <div class="hint">直接从本容器向该地址发一个 NTP 请求，不经过 chronyd，用来判断"这个地址到底能不能用"。</div>
  </div>

  <div class="card">
    <h2>客户端白名单与门控</h2>

    <div class="formrow" style="align-items:flex-start">
      <div style="flex:1 1 420px">
        <div class="lbl hint" style="margin:0 0 4px">允许来问时间的网段（逗号分隔）</div>
        <textarea id="s-allow"></textarea>
      </div>
      <div>
        <div class="lbl hint" style="margin:0 0 4px">切换阈值（秒）</div>
        <input type="number" id="s-failover" min="16" max="600" style="width:110px">
      </div>
      <div>
        <div class="lbl hint" style="margin:0 0 4px">门控阈值（秒）</div>
        <input type="number" id="s-age" min="16" max="600" style="width:110px">
      </div>
    </div>
    <button class="primary" onclick="saveSettings()">保存并生效</button>
    <div class="hint">
      切换阈值：某个上游自己超过这么多秒没更新，就把它运行时摘掉，逼 chrony 立刻改用别的源（默认 36 秒）。<br>
      门控阈值：系统源的样本超过这么多秒就关门、不再应答（默认 48 秒，必须大于切换阈值）。<br>
      改网段会重启 chronyd（约 5–20 秒恢复同步），改阈值 5 秒内自动生效。
    </div>
    <div class="msg" id="s-msg"></div>
  </div>

  <div class="msg" id="g-msg"></div>

  <div class="foot">
    <span id="f-build">-</span>
    <span id="f-disk">-</span>
    <span id="f-now">-</span>
  </div>
</div>

<!-- 手动校时弹窗：只在独立授时模式可用 -->
<div class="modal" id="modal">
  <div class="box">
    <h3>手动校时</h3>
    <div class="sub2">只改变<b>对外授出去的时间</b>（应答包里的时间戳），不改宿主机系统时钟。</div>

    <div class="tabs">
      <button type="button" id="tab-abs" class="act" onclick="mtTab('abs')">直接填正确时间</button>
      <button type="button" id="tab-delta" onclick="mtTab('delta')">填偏差（秒）</button>
    </div>

    <div id="pane-abs">
      <input type="text" id="mt-dt" placeholder="2026-12-12 16:05:00">
      <div class="hint">按面板时区填写；提交时会换算成相对宿主时钟的固定偏移。</div>
    </div>
    <div id="pane-delta" style="display:none">
      <input type="text" id="mt-delta" placeholder="+200 表示授时快 200 秒；-12.5 表示慢 12.5 秒">
      <div class="hint">现场常是"别人告诉你差了几分几秒"，直接填总秒数。上限 ±86400 秒。</div>
    </div>

    <label class="ck">
      <input type="checkbox" id="mt-auto" checked onchange="mtPreview()">
      <span><b>上游恢复后自动让位</b>（推荐勾选）：勾选时，只有在确实没跟上游对齐时才加偏移，
      且上游恢复后若偏差 ≤ <span id="mt-hold">2</span> 秒就静默让位；偏差更大时不让位，而是提示你确认。
      不勾选则无论上游是否可用都强制使用这个偏移。</span>
    </label>

    <div class="prev" id="mt-prev">宿主当前：<b>-</b></div>
    <div class="warnbox" id="mt-warn" style="display:none"></div>

    <div class="actions">
      <button type="button" class="danger" onclick="clearManual()">清除偏移</button>
      <button type="button" onclick="closeManual()">取消</button>
      <button type="button" class="primary" onclick="submitManual()">保存</button>
    </div>
  </div>
</div>

<script>
const CSRF = document.querySelector('meta[name=csrf]').content;
let last = null;

/* chrony 给的根距离是 "0.016601300 seconds"，转成 ms 好读 */
function fmtDelay(s){
  if (!s) return '-';
  const v = parseFloat(String(s));
  if (isNaN(v)) return String(s);
  return v >= 1 ? v.toFixed(1)+' s' : (v*1000).toFixed(1)+' ms';
}

/* ---------------- 大屏时钟 ---------------- */
let tzName = null, offMs = 0, fmtDate = null, fmtTime = null;

function ensureFormatters(tz){
  if (tzName === tz) return;
  tzName = tz;
  fmtDate = new Intl.DateTimeFormat('zh-CN',{timeZone:tz,year:'numeric',month:'long',day:'numeric',weekday:'long'});
  fmtTime = new Intl.DateTimeFormat('en-GB',{timeZone:tz,hour12:false,hour:'2-digit',minute:'2-digit',second:'2-digit'});
}

function offsetLabel(tz){
  const s = new Intl.DateTimeFormat('en-US',{timeZone:tz,timeZoneName:'shortOffset'}).format(new Date());
  return s.split(', ').pop().replace('GMT','UTC');
}

function tick(){
  if (!fmtTime) return;
  const d = new Date(Date.now() + offMs);          // 服务器时间
  const parts = fmtTime.formatToParts(d);
  const g = t => (parts.find(p=>p.type===t)||{}).value || '--';
  document.getElementById('hh').textContent = g('hour');
  document.getElementById('mm').textContent = g('minute');
  document.getElementById('ss').textContent = g('second');
}
setInterval(tick, 200);

/* ---------------- 面板数据 ---------------- */
function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));}

async function api(action, body){
  const opt = body ? {method:'POST', body:new URLSearchParams({...body, csrf:CSRF})} : {method:'GET'};
  const r = await fetch('api.php?action='+action, opt);
  let j = null;
  try { j = await r.json(); } catch(e){}
  if (r.status === 401) { location.href = 'login.php'; return {}; }
  return j || {ok:false, error:'接口无响应'};
}

function stateTag(s){
  if (s.selected) return '<span class="tag sel">当前源</span>';
  if (s.state === '+') return '<span class="tag cand">候选</span>';
  if (s.state === 'x' || s.state === '~') return '<span class="tag bad">不可达</span>';
  if (s.state === '?') return '<span class="tag">未测</span>';
  if (s.state === '-') return '<span class="tag bad">被淘汰</span>';
  return '<span class="tag">'+esc(s.state)+'</span>';
}

async function refresh(){
  let d;
  try { d = await api('state'); } catch(e){ return; }
  if (!d || !d.gate) return;

  const g = d.gate || {};
  const tr = d.tracking || {};

  /* 校准：每次刷新用服务器时间重算偏移，浏览器时钟偏了也不影响大屏 */
  if (d.server_ms) { offMs = d.server_ms - Date.now(); d._fetched = Date.now(); }
  ensureFormatters(d.tz || 'Asia/Shanghai');
  const dd = new Date(Date.now() + offMs);
  document.getElementById('clk-date').textContent = fmtDate.format(dd);
  document.getElementById('clk-tz').textContent = (d.tz||'') + ' · ' + offsetLabel(d.tz||'Asia/Shanghai');
  tick();

  /* 状态灯 */
  const hero = document.getElementById('hero');
  const dot  = document.getElementById('dot');
  const lt   = document.getElementById('lamp-txt');
  const ls   = document.getElementById('lamp-sub');
  const quar = Object.keys(g.quarantined||{});
  const pol  = (d.settings && d.settings.policy) || 'strict';
  const ofs  = d.offset || {delta:0, effective:false, state:'none', pin:false, holdoff:2};
  const synced = !!g.open;

  hero.classList.toggle('closed', pol==='strict' && !synced);
  hero.classList.toggle('open', synced);

  const fmtMs = s => (s>=0?'+':'') + (Math.abs(s)>=60
      ? (Math.trunc(s/60)+'分'+Math.round(Math.abs(s)%60)+'秒')
      : (Math.round(s*10)/10+'秒'));

  if (pol==='strict' && !synced){
    dot.className='dot bad'; lt.textContent='已拒服'; lt.style.color='var(--bad)';
    ls.innerHTML = esc(g.reason||'未与上游对齐') + '<br><span style="color:var(--dim)">对 123 端口的请求一律不回包</span>';
  } else if (ofs.effective){
    dot.className='dot warn'; lt.textContent='手动授时'; lt.style.color='var(--warn)';
    ls.innerHTML = '人为偏移 <b style="color:var(--warn)">'+fmtMs(ofs.delta)+'</b>'+(ofs.pin?'（强制生效）':'')
      + '<br>未与任何上游对齐 · 客户端拿到的是本机时钟'
      + '<br><span style="color:var(--dim)">客户端会在下一轮轮询后生效</span>';
  } else if (synced){
    dot.className='dot ok'; lt.textContent='同步中'; lt.style.color='var(--ok)';
    ls.innerHTML = '源 '+esc(g.source_name||g.source||'-')+(g.source_name?' <span class="mono">('+esc(g.source)+')</span>':'')
      + '<br>stratum '+(tr['Stratum']||'-')+' · 根距离 '+esc(fmtDelay(tr['Root delay']))
      + '<br>宿主与上游偏差 '+esc(tr['Last offset']||'-')+(ofs.state==='yielded'||ofs.state==='conflict'?' · 手动偏移 '+fmtMs(ofs.delta)+'（'+esc(ofs.state==='yielded'?'已让位':'未生效')+'）':'')
      + (quar.length?' <br><span style="color:var(--warn)">已摘除：'+esc(quar.join(', '))+'</span>':'');
  } else {
    dot.className='dot warn'; lt.textContent='本地时钟'; lt.style.color='var(--warn)';
    ls.innerHTML = '未与上游对齐 · 独立授时模式'
      + '<br><span style="color:var(--dim)">本机晶振约每天漂 1–2 秒</span>';
  }

  /* 独立授时模式常驻横幅 */
  const pb = document.getElementById('pol-banner');
  if (pol==='standalone'){
    pb.style.display='block';
    pb.innerHTML = '<b style="color:var(--warn)">独立授时模式</b> — 上游失联时不再停止对外授时，改用本机时钟（stratum 10）。'
      + (ofs.effective?' <b style="color:var(--warn)">当前另加手动偏移 '+fmtMs(ofs.delta)+'。</b>':'')
      + '<div class="hint">时间可能与真实时间有偏差，客户端无法自行判断。改回严格模式请点顶栏那个开关。</div>';
  } else {
    pb.style.display='none';
  }

  /* 状态化按钮 */
  const btnM = document.getElementById('btn-manual');
  if (pol==='standalone'){
    btnM.style.display='inline-block';
    btnM.className = 'btn-manual';
    if (ofs.state==='pinned'){ btnM.classList.add('pin'); btnM.textContent='手动校时 · '+fmtMs(ofs.delta)+'（强制）'; }
    else if (ofs.effective){ btnM.classList.add('on'); btnM.textContent='手动校时 · '+fmtMs(ofs.delta); }
    else if (ofs.state==='yielded'){ btnM.classList.add('yielded'); btnM.textContent='手动校时 · '+fmtMs(ofs.delta)+'（已让位）'; }
    else if (ofs.state==='conflict'){ btnM.classList.add('pin'); btnM.textContent='手动校时 · '+fmtMs(ofs.delta)+'（未生效）'; }
    else { btnM.textContent='手动校时'; }
  } else {
    btnM.style.display='none';
  }
  last = d;

  const b = document.getElementById('banner');
  if (pol==='strict' && !synced){
    b.className = 'banner closed';
    b.style.display = 'block';
    b.innerHTML = '<b style="color:var(--bad)">大门关闭</b> — ' + esc(g.reason||'未知原因')
      + '<div class="hint">关闭期间不回任何包，客户端会判定本服务器不可用；这是刻意的——宁可不给，也不给假时间。</div>';
  } else {
    b.style.display = 'none';
  }

  document.getElementById('k-src').textContent = g.source_name ? g.source_name+' ('+g.source+')' : (g.source || '-');
  document.getElementById('k-age').textContent = (g.last_age==null?'-':g.last_age+' 秒前');
  document.getElementById('k-max').textContent = (d.settings.gate_max_age||'-')+' 秒';
  document.getElementById('k-str').textContent = tr['Stratum'] || '-';

  /* 上游表：配置里是域名，chronyc 只给 IP，靠 ipmap 对上号 */
  const ipowner = {};
  Object.keys(d.ipmap||{}).forEach(a => (d.ipmap[a]||[]).forEach(ip => ipowner[ip]=a));
  const byAddr = {};
  (d.sources||[]).forEach(s => { const a = ipowner[s.addr]; if(a) byAddr[a]=s; });
  const rows = (d.upstreams||[]).map(u=>{
    const s = byAddr[u.addr];
    let st;
    if (quar.includes(u.addr)) st = '<span class="tag bad">已摘除 '+(g.quarantined[u.addr]||'')+'s</span>';
    else if (s) st = stateTag(s);
    else st = u.enabled?'<span class="tag">待生效</span>':'<span class="tag">已停用</span>';
    const reach = s ? s.reach : '-';
    const age = s ? (s.lastrx||'-') : '-';
    const str = s ? s.stratum : '-';
    const poll = s ? (Math.pow(2,s.poll)+'s') : '-';
    const ips = (d.ipmap||{})[u.addr]||[];
    return '<tr>'
      + '<td>'+st+'</td>'
      + '<td class="mono">'+esc(u.addr)+(u.port!=123?':'+u.port:'')+(u.prefer?' <span class="tag cand">prefer</span>':'')
      +   (ips.length? '<div class="hint mono" style="font-size:11px">'+esc(ips.join(' '))+'</div>' : '')+'</td>'
      + '<td>'+str+'</td><td>'+poll+'</td><td class="mono">'+reach+'</td><td>'+age+'</td>'
      + '<td style="color:var(--dim)">'+esc(u.note)+'</td>'
      + '<td style="white-space:nowrap">'
      +   '<button onclick="toggleUp('+u.id+')">'+(u.enabled?'停用':'启用')+'</button> '
      +   '<button onclick="preferUp('+u.id+')">'+(u.prefer?'取消优先':'强制优先')+'</button> '
      +   '<button class="danger" onclick="delUp('+u.id+',\''+esc(u.addr)+'\')">删除</button>'
      + '</td></tr>';
  });
  document.getElementById('ups').innerHTML = rows.length?rows.join(''):'<tr><td colspan="8" style="color:var(--dim)">还没有上游</td></tr>';

  document.getElementById('s-allow').value = d.settings.allow||'';
  document.getElementById('s-age').value = d.settings.gate_max_age||48;
  document.getElementById('s-failover').value = d.settings.failover_age||36;

  /* 授时策略开关：在顶栏，状态同时反映在整条顶栏的配色上 */
  const sw = document.getElementById('pol-switch');
  sw.className = 'switch ' + (pol==='standalone' ? 'off' : 'on');
  document.getElementById('pol-state').textContent = pol==='standalone' ? '独立授时模式' : '严格模式';
  document.getElementById('top').classList.toggle('standalone', pol==='standalone');
  document.getElementById('brand').textContent = pol==='standalone'
    ? 'NTP 时间服务 · 独立授时模式（时间可能与真实时间有偏差）'
    : 'NTP 时间服务 · 上游失联即停止对外授时';
  const holdEl = document.getElementById('mt-hold');
  if (holdEl) holdEl.textContent = (d.settings.holdoff||2);

  const bi = d.build||{};
  document.getElementById('f-build').textContent = '版本 '+bi.version+'（'+String(bi.commit).slice(0,8)+'，'+bi.build_time+'）';
  document.getElementById('f-disk').textContent = '/data 剩余 '+d.disk_free_mb+' MB';
  document.getElementById('f-now').textContent = '刷新于 '+d.now;
}

async function addUpstream(){
  const addr=document.getElementById('add-addr').value.trim();
  if(!addr) return;
  const r=await api('add',{addr, port:document.getElementById('add-port').value, note:document.getElementById('add-note').value});
  document.getElementById('g-msg').textContent = r.ok?r.message:r.error;
  if(r.ok){document.getElementById('add-addr').value='';document.getElementById('add-note').value='';}
  refresh();
}
async function delUp(id,addr){ if(!confirm('删除上游 '+addr+' ?'))return; const r=await api('del',{id}); document.getElementById('g-msg').textContent=r.ok?r.message:r.error; refresh(); }
async function toggleUp(id){ const r=await api('toggle',{id}); document.getElementById('g-msg').textContent=r.ok?r.message:r.error; refresh(); }
async function preferUp(id){ const r=await api('prefer',{id}); document.getElementById('g-msg').textContent=r.ok?r.message:r.error; refresh(); }

async function testUpstream(){
  const host=document.getElementById('t-host').value.trim();
  const out=document.getElementById('t-out');
  if(!host) return;
  out.textContent='探测中…';
  const r=await api('test',{host, port:document.getElementById('t-port').value});
  const x=(r.result||{});
  out.textContent = x.ok
    ? '可用 · '+x.ip+' · stratum '+x.stratum+' · RTT '+x.rtt_ms+'ms · 偏差 '+x.offset_ms+'ms · refid '+x.refid
    : '不可用 · '+(x.error||'未知错误')+(x.ip?' ('+x.ip+')':'');
  out.style.color = x.ok?'var(--ok)':'var(--bad)';
}

async function saveSettings(){
  const r=await api('settings',{allow:document.getElementById('s-allow').value,
                                gate_max_age:document.getElementById('s-age').value,
                                failover_age:document.getElementById('s-failover').value});
  document.getElementById('s-msg').textContent = r.ok?r.message:r.error;
  setTimeout(refresh,1500);
}

/* ---------------- 授时策略 ---------------- */
async function togglePolicy(){
  const pol = (last && last.settings && last.settings.policy) || 'strict';
  if (pol === 'strict'){
    const ok = confirm('要关闭「上游失联即停止对外授时」吗？\n\n'
      + '· 关闭后：没有上游时本机仍然用「自己的时钟」对外授时，对外 stratum 10\n'
      + '· 代价：本机时钟每天约漂 1–2 秒；若从未校准过，偏差可能是分钟级甚至更大\n'
      + '· 客户端无法自行判断这台服务器的时间是否可信\n\n'
      + '适合完全没有外网的内网。确定要关闭吗？');
    if (!ok) return;
    const r = await api('policy',{value:'standalone', confirm:'STANDALONE'});
    document.getElementById('g-msg').textContent = r.ok?r.message:r.error;
  } else {
    if (!confirm('切回严格模式？\n\n上游失联时会重新停止对外授时；手动校时的偏移会被清零。')) return;
    const r = await api('policy',{value:'strict', confirm:'STRICT'});
    document.getElementById('g-msg').textContent = r.ok?r.message:r.error;
  }
  refresh();
}

/* ---------------- 手动校时 ---------------- */
let curTab = 'abs';

function hostNow(){
  if (!last || !last.host_ms) return Date.now();
  return last.host_ms + (Date.now() - (last._fetched || Date.now()));
}
function pad(n){ return String(n).padStart(2,'0'); }
function fmtLocal(ms){
  const d = new Date(ms);
  return d.getFullYear()+'-'+pad(d.getMonth()+1)+'-'+pad(d.getDate())+' '
       + pad(d.getHours())+':'+pad(d.getMinutes())+':'+pad(d.getSeconds());
}

function mtTab(t){
  curTab = t;
  document.getElementById('tab-abs').classList.toggle('act', t==='abs');
  document.getElementById('tab-delta').classList.toggle('act', t==='delta');
  document.getElementById('pane-abs').style.display = t==='abs'?'block':'none';
  document.getElementById('pane-delta').style.display = t==='delta'?'block':'none';
  mtPreview();
}

function curDelta(){
  if (curTab === 'delta'){
    const v = parseFloat(document.getElementById('mt-delta').value);
    return isNaN(v) ? null : v;
  }
  const s = document.getElementById('mt-dt').value.trim();
  const m = s.match(/^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::(\d{2}))?$/);
  if (!m) return null;
  const t = new Date(+m[1], +m[2]-1, +m[3], +m[4], +m[5], +(m[6]||0)).getTime();
  return (t - hostNow())/1000;
}

function mtPreview(){
  const prev = document.getElementById('mt-prev');
  const warn = document.getElementById('mt-warn');
  const host = hostNow();
  const dl = curDelta();
  if (dl === null){
    prev.innerHTML = '宿主当前：<b>'+fmtLocal(host)+'</b>';
    warn.style.display='none';
    return;
  }
  const msgs = [];
  if (dl < -30) msgs.push('时间将<b>倒退 '+Math.round(Math.abs(dl))+' 秒</b>：客户端会拒绝这种回退并进入长时间追赶；本机日志时间戳也会乱序。');
  if (Math.abs(dl) > 3600) msgs.push('偏差超过 1 小时：部分客户端（尤其 Windows w32time）会直接拒绝同步，而不是慢慢纠。');
  if (Math.abs(dl) > 86400) msgs.push('偏差超过 24 小时，不会允许保存。');
  if (!document.getElementById('mt-auto').checked) msgs.push('<b>未勾选自动让位</b>：即使上游恢复，本机仍继续发送人为偏移的时间，客户端无法察觉。');
  prev.innerHTML = '宿主当前：<b>'+fmtLocal(host)+'</b> → 将授时：<b style="color:var(--warn)">'
    + fmtLocal(host + dl*1000)+'</b>（偏移 '+(dl>=0?'+':'')+Math.round(dl*10)/10+' 秒）';
  if (msgs.length){ warn.innerHTML = msgs.join('<br>'); warn.style.display='block'; }
  else warn.style.display='none';
}

function openManual(){
  const pol = (last && last.settings && last.settings.policy) || 'strict';
  if (pol !== 'standalone'){ alert('只有独立授时模式下才能手动校时'); return; }
  document.getElementById('mt-dt').value = fmtLocal(hostNow());
  document.getElementById('mt-delta').value = '';
  document.getElementById('mt-auto').checked = true;
  mtTab('abs');
  document.getElementById('modal').classList.add('show');
}
function closeManual(){ document.getElementById('modal').classList.remove('show'); }

async function submitManual(){
  const dl = curDelta();
  if (dl === null){ alert(curTab==='abs' ? '时间格式应为 2026-12-12 16:05:00' : '偏差请填秒数，例如 +200'); return; }
  if (Math.abs(dl) > 86400){ alert('偏差超过 ±24 小时，请直接改宿主系统时间'); return; }
  const pin = !document.getElementById('mt-auto').checked;
  if (pin && !confirm('你没有勾选「上游恢复后自动让位」。\n\n这表示：即使上游恢复，本机仍继续发送偏移 '
      + Math.round(dl) + ' 秒的时间，客户端无法察觉；若内网还有另一台对准的服务器，客户端会在两者之间来回跳。\n\n确定吗？')) return;

  const body = { mode: curTab==='abs' ? 'absolute' : 'delta', pin: pin?'1':'', confirm:'1' };
  if (curTab === 'abs') body.datetime = document.getElementById('mt-dt').value.trim();
  else body.delta = String(dl);

  const r = await api('settime', body);
  if (r.ok){ closeManual(); document.getElementById('g-msg').textContent = r.message; }
  else alert(r.error||'保存失败');
  refresh();
}

async function clearManual(){
  if (!confirm('清除手动偏移？对外授时将回到宿主时钟原样。')) return;
  const r = await api('cleartime',{});
  if (r.ok){ closeManual(); document.getElementById('g-msg').textContent = r.message; }
  else alert(r.error||'失败');
  refresh();
}

refresh();
setInterval(refresh, 10000);
</script>
</body>
</html>
