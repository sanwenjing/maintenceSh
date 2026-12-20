<?php
declare(strict_types=1);
?>
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>mosquitto 管理面板</title>
<link rel="stylesheet" href="assets/app.css">
</head>
<body>

<!-- 登录框默认可见：万一前端脚本出错，至少不会看到一片空白 -->
<div id="login" class="login-mask">
  <form class="login-box" id="login-form" autocomplete="off">
    <h1>mosquitto 管理面板</h1>
    <p class="muted">账号与容器里的 <code>PANEL_USER</code> 一致，密码见 <code>/mosquitto/data/admin.secret</code> 或首次启动日志</p>
    <label>用户名<input name="user" id="login-user" value="admin" required></label>
    <label>密码<input name="pass" id="login-pass" type="password" required></label>
    <label id="captcha-box" class="hidden">验证码（看不清就点图换一张）
      <span class="captcha-row">
        <input name="captcha" id="login-captcha" autocomplete="off" maxlength="6" placeholder="6 位数字" inputmode="numeric">
        <img id="captcha-img" alt="验证码" title="点一下换一张">
      </span>
    </label>
    <button type="submit" class="primary">登录</button>
    <div class="err" id="login-err"></div>
  </form>
</div>

<div id="app" class="hidden">
  <header class="topbar">
    <div class="brand">
      <span class="dot" id="status-dot"></span>
      <strong>mosquitto</strong>
      <span class="muted" id="broker-version">—</span>
    </div>
    <nav class="tabs">
      <button data-tab="overview" class="active">概览</button>
      <button data-tab="clients">用户</button>
      <button data-tab="roles">角色 / ACL</button>
      <button data-tab="mqtt">调试台</button>
      <button data-tab="logs">日志</button>
    </nav>
    <div class="topbar-right">
      <span class="muted" id="build-info"></span>
      <button id="logout" class="ghost">退出</button>
    </div>
  </header>

  <main>
    <!-- 概览 -->
    <section id="tab-overview" class="panel active">
      <div class="cards" id="stat-cards"></div>
      <h2>在线客户端 <span class="muted small">按 broker 日志配对得出，不是 broker 的权威计数</span></h2>
      <div class="table-wrap">
        <table id="online-table">
          <thead><tr><th>clientid</th><th>IP</th><th>协议 / keepalive / 用户</th></tr></thead>
          <tbody></tbody>
        </table>
      </div>
    </section>

    <!-- 用户 -->
    <section id="tab-clients" class="panel">
      <div class="toolbar">
        <h2>用户 <span class="muted small" id="clients-count"></span></h2>
        <input id="client-filter" placeholder="按用户名过滤" class="search">
      </div>
      <div class="table-wrap">
        <table id="clients-table">
          <thead>
            <tr><th>用户名</th><th>clientid</th><th>角色</th><th>在线</th><th>IP</th><th>状态</th><th>操作</th></tr>
          </thead>
          <tbody></tbody>
        </table>
      </div>
      <details class="box">
        <summary>新建用户</summary>
        <form id="form-client-create" class="row-form">
          <label>用户名<input name="username" required></label>
          <label>密码<input name="password" type="text" required></label>
          <label>clientid（可选）<input name="clientid"></label>
          <button class="primary" type="submit">创建</button>
        </form>
      </details>
    </section>

    <!-- 角色 -->
    <section id="tab-roles" class="panel">
      <div class="toolbar">
        <h2>角色与 ACL</h2>
        <form id="form-role-create" class="row-form inline">
          <input name="rolename" placeholder="新角色名" required>
          <button class="primary" type="submit">建角色</button>
        </form>
      </div>
      <div id="roles-list" class="roles-list"></div>
    </section>

    <!-- 调试台 -->
    <section id="tab-mqtt" class="panel">
      <div class="two-col">
        <div class="box">
          <h2>发布</h2>
          <form id="form-pub">
            <label>topic<input name="topic" placeholder="devices/1/cmd" required></label>
            <label>payload<textarea name="payload" rows="5" placeholder='{"cmd":"reboot"}'></textarea></label>
            <div class="row-form">
              <label class="check"><input type="checkbox" name="retain"> retain</label>
              <label>QoS
                <select name="qos">
                  <option value="0">0</option>
                  <option value="1" selected>1</option>
                  <option value="2">2</option>
                </select>
              </label>
              <button class="primary" type="submit">发送</button>
            </div>
          </form>
        </div>

        <div class="box">
          <h2>订阅</h2>
          <form id="form-sub" class="row-form inline">
            <input name="topic" value="#" placeholder="要订阅的 topic，支持通配符">
            <button class="primary" type="submit" id="sub-btn">开始</button>
            <button type="button" class="ghost" id="sub-stop" disabled>停止</button>
          </form>
          <pre id="sub-out" class="console">未开始。订阅用后端 mosquitto_sub 拉流，不依赖浏览器 WebSocket。</pre>
        </div>
      </div>
    </section>

    <!-- 日志 -->
    <section id="tab-logs" class="panel">
      <div class="toolbar">
        <h2>broker 日志</h2>
        <div class="row-form inline">
          <input id="log-filter" placeholder="关键字过滤" class="search">
          <label class="check"><input type="checkbox" id="log-auto"> 自动刷新</label>
          <button id="log-refresh" class="primary">刷新</button>
        </div>
      </div>
      <div class="box log-switch">
        <label class="check">
          <input type="checkbox" id="log-to-disk">
          <span>日志写盘</span>
        </label>
        <span class="muted small" id="log-to-disk-hint">默认关：日志只留内存（最近 2MB，重启清空），不磨闪存。开：把日志增量写入 /mosquitto/log/mosquitto.log（20MB 封顶，满了截断旧的），排查完记得关。</span>
      </div>
      <pre id="log-out" class="console log">（空）</pre>
    </section>
  </main>
</div>

<div id="toast" class="toast hidden"></div>

<script src="assets/app.js"></script>
</body>
</html>
