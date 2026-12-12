<?php
require __DIR__ . '/lib.php';
boot_session();

if (auth_has_password() && logged_in()) {
    header('Location: index.php');
    exit;
}
if (!auth_has_password()) {
    header('Location: setup.php');
    exit;
}

$err = '';
$rl  = rl_check();

if (($_SERVER['REQUEST_METHOD'] ?? 'GET') === 'POST') {
    if (!csrf_ok()) {
        $err = '页面已过期，请刷新后重试';
    } elseif ($rl['blocked']) {
        $err = '尝试次数过多，请 ' . ceil($rl['wait'] / 60) . ' 分钟后再试';
    } else {
        $v = auth_verify((string) ($_POST['pass'] ?? ''));
        if ($v['ok']) {
            rl_note(true);
            session_regenerate_id(true);
            unset($_SESSION['csrf']);
            $_SESSION['login_at'] = time();
            $_SESSION['via']      = $v['via'];
            header('Location: index.php');
            exit;
        }
        rl_note(false);
        $r2  = rl_check();
        $err = $r2['blocked']
             ? '口令不对，失败次数过多，请 5 分钟后再试'
             : '口令不对（还可试 ' . $r2['left'] . ' 次）';
    }
}
?>
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>登录 · NTP 时间服务</title>
<style>
  :root{--bg:#0f1720;--card:#17212b;--line:#243040;--fg:#e6edf3;--dim:#8b9bad;--bad:#f85149;--accent:#2f81f7}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
       display:flex;align-items:center;justify-content:center;min-height:100vh}
  .box{width:380px;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:26px}
  h1{font-size:17px;margin:0 0 4px}
  .sub{color:var(--dim);font-size:12px;margin-bottom:18px}
  label{display:block;color:var(--dim);font-size:12px;margin:12px 0 4px}
  input{width:100%;background:#0d141b;border:1px solid var(--line);color:var(--fg);border-radius:6px;padding:9px 10px;font-size:14px;font-family:inherit}
  input.ro{color:var(--dim);background:#0a1017}
  button{width:100%;margin-top:18px;background:var(--accent);border:none;color:#fff;font-weight:600;border-radius:6px;padding:10px;font-size:14px;cursor:pointer}
  .err{color:var(--bad);font-size:12px;margin-top:12px;min-height:18px}
  .hint{color:var(--dim);font-size:12px;margin-top:14px;line-height:1.7}
  code{background:#0a1017;border:1px solid var(--line);border-radius:4px;padding:1px 5px;font-size:12px}
</style>
</head>
<body>
<form class="box" method="post" autocomplete="off">
  <h1>NTP 时间服务</h1>
  <div class="sub">局域网时间源控制台</div>

  <label>用户名</label>
  <input class="ro" type="text" value="admin" readonly>

  <label>密码</label>
  <input type="password" name="pass" autofocus required placeholder="密码，或 docker logs 里的恢复码">
  <input type="hidden" name="csrf" value="<?= htmlspecialchars(csrf_token()) ?>">

  <button type="submit">登录</button>
  <div class="err"><?= htmlspecialchars($err) ?></div>

  <div class="hint">
    忘记密码？在宿主机执行<br>
    <code>docker exec ntpsrv php83 /html/cli.php recovery</code><br>
    会打印当前恢复码，<b>直接把它填进上面的密码框</b>即可登录。恢复码每次容器启动都会换新，只认最新一把。
  </div>
</form>
</body>
</html>
