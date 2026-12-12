<?php
/**
 * 首次设置密码。
 *   开窗条件：还没有密码，且距首次启动不超过 SETUP_WINDOW（默认 300 秒）。
 *   窗口起点在 auth.json 里写死，容器重启不会重新开窗 —— 否则"安全窗口"名存实亡。
 *   窗口过了，必须出示恢复码（docker logs / cli.php recovery）才能设置。
 */
require __DIR__ . '/lib.php';
boot_session();

if (auth_has_password()) {
    header('Location: ' . (logged_in() ? 'index.php' : 'login.php'));
    exit;
}

$a       = auth_load();
$left    = max(0, (int) $a['setup_deadline'] - time());
$expired = ($a['setup_deadline'] > 0 && $left <= 0);
$err     = '';
$rl      = rl_check();

if (($_SERVER['REQUEST_METHOD'] ?? 'GET') === 'POST') {
    $p1 = (string) ($_POST['pass'] ?? '');
    $p2 = (string) ($_POST['pass2'] ?? '');
    $rc = (string) ($_POST['recovery'] ?? '');

    if (!csrf_ok()) {
        $err = '页面已过期，请刷新后重试';
    } elseif ($expired || (int) $a['setup_deadline'] <= 0) {
        if ($rl['blocked']) {
            $err = '尝试次数过多，请 ' . ceil($rl['wait'] / 60) . ' 分钟后再试';
        } elseif (!auth_verify_recovery($rc)) {
            rl_note(false);
            $err = '恢复码不对。在宿主机执行 docker exec ntpsrv php83 /html/cli.php recovery 取当前码';
        } elseif (strlen($p1) < 8) {
            $err = '密码至少 8 位';
        } elseif ($p1 !== $p2) {
            $err = '两次输入不一致';
        } else {
            rl_note(true);
            $a['hash']           = password_hash($p1, PASSWORD_DEFAULT);
            $a['setup_deadline'] = 0;
            auth_save($a);
            session_regenerate_id(true);
            unset($_SESSION['csrf']);
            $_SESSION['login_at'] = time();
            $_SESSION['via']      = 'password';
            header('Location: index.php');
            exit;
        }
    } elseif (strlen($p1) < 8) {
        $err = '密码至少 8 位';
    } elseif ($p1 !== $p2) {
        $err = '两次输入不一致';
    } else {
        $a['hash']           = password_hash($p1, PASSWORD_DEFAULT);
        $a['setup_deadline'] = 0;
        auth_save($a);
        session_regenerate_id(true);
        unset($_SESSION['csrf']);
        $_SESSION['login_at'] = time();
        $_SESSION['via']      = 'password';
        header('Location: index.php');
        exit;
    }
}
?>
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>设置密码 · NTP 时间服务</title>
<style>
  :root{--bg:#0f1720;--card:#17212b;--line:#243040;--fg:#e6edf3;--dim:#8b9bad;--bad:#f85149;--warn:#d29922;--ok:#3fb950;--accent:#2f81f7}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;
       display:flex;align-items:center;justify-content:center;min-height:100vh}
  .box{width:420px;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:26px}
  h1{font-size:17px;margin:0 0 4px}
  .sub{color:var(--dim);font-size:12px;margin-bottom:14px}
  label{display:block;color:var(--dim);font-size:12px;margin:12px 0 4px}
  input{width:100%;background:#0d141b;border:1px solid var(--line);color:var(--fg);border-radius:6px;padding:9px 10px;font-size:14px;font-family:inherit}
  button{width:100%;margin-top:18px;background:var(--accent);border:none;color:#fff;font-weight:600;border-radius:6px;padding:10px;font-size:14px;cursor:pointer}
  .err{color:var(--bad);font-size:12px;margin-top:12px;min-height:18px}
  .note{border-radius:8px;padding:10px 12px;font-size:12px;line-height:1.7;margin-bottom:6px}
  .note.win{background:rgba(63,185,80,.08);border:1px solid rgba(63,185,80,.35);color:#9be8a5}
  .note.exp{background:rgba(210,153,34,.08);border:1px solid rgba(210,153,34,.4);color:#e8cf94}
  .hint{color:var(--dim);font-size:12px;margin-top:14px;line-height:1.7}
  code{background:#0a1017;border:1px solid var(--line);border-radius:4px;padding:1px 5px;font-size:12px}
</style>
</head>
<body>
<form class="box" method="post" autocomplete="off">
  <h1>首次设置密码</h1>
  <div class="sub">用户名固定 admin。这一步只做一次。</div>

  <?php if (!$expired && $left > 0): ?>
    <div class="note win">免密设置窗口开启中，还剩 <b><?= (int) ceil($left / 60) ?></b> 分钟（<?= $left ?> 秒）。超时后需要用恢复码才能设置。</div>
  <?php else: ?>
    <div class="note exp">免密设置窗口已关闭。请先在宿主机执行<br>
      <code>docker logs ntpsrv | grep 恢复码</code> 或 <code>docker exec ntpsrv php83 /html/cli.php recovery</code><br>
      把打印出来的恢复码填在下面。</div>
  <?php endif; ?>

  <label>新密码（至少 8 位）</label>
  <input type="password" name="pass" required minlength="8">

  <label>再输一次</label>
  <input type="password" name="pass2" required minlength="8">

  <?php if ($expired || (int) $a['setup_deadline'] <= 0): ?>
    <label>恢复码</label>
    <input type="text" name="recovery" placeholder="NTPR-XXXX-XXXX-XXXX-XXXX" required>
  <?php endif; ?>

  <input type="hidden" name="csrf" value="<?= htmlspecialchars(csrf_token()) ?>">
  <button type="submit">设置并进入面板</button>
  <div class="err"><?= htmlspecialchars($err) ?></div>

  <div class="hint">
    面板里随时可以改密码；忘记密码时用 <code>docker logs</code> 里那条恢复码登录，改密码不会让恢复码失效。
  </div>
</form>
</body>
</html>
