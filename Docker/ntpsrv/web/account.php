<?php
require __DIR__ . '/lib.php';
require_login();

$msg = '';
$err = '';
$newcode = '';
$via = $_SESSION['via'] ?? 'password';

if (($_SERVER['REQUEST_METHOD'] ?? 'GET') === 'POST') {
    if (!csrf_ok()) {
        $err = '页面已过期，请刷新后重试';
    } else {
        $do = (string) ($_POST['do'] ?? '');
        $v  = auth_verify((string) ($_POST['pass'] ?? ''));
        if (!$v['ok']) {
            rl_note(false);
            $err = '当前密码（或恢复码）不对';
        } elseif ($do === 'chpass') {
            $p1 = (string) ($_POST['new'] ?? '');
            $p2 = (string) ($_POST['new2'] ?? '');
            if (strlen($p1) < 8) {
                $err = '新密码至少 8 位';
            } elseif ($p1 !== $p2) {
                $err = '两次输入不一致';
            } else {
                $a = auth_load();
                $a['hash'] = password_hash($p1, PASSWORD_DEFAULT);
                auth_save($a);
                $_SESSION['via'] = 'password';
                $msg = '密码已更新。恢复码不变，仍然可以用它登录。';
                $via = 'password';
            }
        } elseif ($do === 'newrecovery') {
            $a = auth_load();
            $a['recovery'] = recovery_new();
            auth_save($a);
            error_log('[ntpsrv] 恢复码已重新生成：' . $a['recovery']);
            $newcode = $a['recovery'];
            $msg = '新的恢复码已生成，同时已写入 docker logs（本页只显示这一次）。旧恢复码立刻作废。';
        }
    }
}
$build = build_info();
?>
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>账号 · NTP 时间服务</title>
<style>
  :root{--bg:#0f1720;--card:#17212b;--line:#243040;--fg:#e6edf3;--dim:#8b9bad;--bad:#f85149;--ok:#3fb950;--warn:#d29922;--accent:#2f81f7}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif}
  .wrap{max-width:720px;margin:0 auto;padding:24px 16px 60px}
  h1{font-size:19px;margin:0 0 16px}
  .card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin-bottom:16px}
  .card h2{font-size:14px;margin:0 0 12px;color:var(--dim);font-weight:600}
  label{display:block;color:var(--dim);font-size:12px;margin:10px 0 4px}
  input{width:100%;max-width:340px;background:#0d141b;border:1px solid var(--line);color:var(--fg);border-radius:6px;padding:8px 10px;font-size:13px;font-family:inherit}
  button{background:var(--accent);border:none;color:#fff;font-weight:600;border-radius:6px;padding:8px 14px;font-size:13px;cursor:pointer;margin-top:14px}
  button.ghost{background:#22303d;font-weight:400;border:1px solid var(--line)}
  .ok{color:var(--ok);font-size:13px;margin-top:12px}
  .err{color:var(--bad);font-size:13px;margin-top:12px}
  .hint{color:var(--dim);font-size:12px;margin-top:10px;line-height:1.7}
  .code{font-family:ui-monospace,Consolas,monospace;font-size:20px;letter-spacing:2px;color:#ffd479;
        background:#0a1017;border:1px solid var(--warn);border-radius:8px;padding:12px 14px;margin-top:12px;display:inline-block}
  a{color:var(--accent);text-decoration:none}
  code{background:#0a1017;border:1px solid var(--line);border-radius:4px;padding:1px 5px;font-size:12px}
</style>
</head>
<body>
<div class="wrap">
  <h1>账号</h1>

  <?php if ($via === 'recovery'): ?>
    <div class="card" style="border-color:var(--warn)">
      <b style="color:var(--warn)">你正在用恢复码登录。</b>
      <div class="hint" style="margin-top:6px">恢复码是从 docker logs 取到的临时凭证。建议现在改一个密码，改完恢复码依然有效。</div>
    </div>
  <?php endif; ?>

  <?php if ($msg !== ''): ?><div class="ok"><?= htmlspecialchars($msg) ?></div><?php endif; ?>
  <?php if ($newcode !== ''): ?><div class="code"><?= htmlspecialchars($newcode) ?></div><?php endif; ?>
  <?php if ($err !== ''): ?><div class="err"><?= htmlspecialchars($err) ?></div><?php endif; ?>

  <form class="card" method="post" autocomplete="off">
    <h2>修改密码</h2>
    <label>当前密码（或恢复码）</label>
    <input type="password" name="pass" required>
    <label>新密码（至少 8 位）</label>
    <input type="password" name="new" required minlength="8">
    <label>再输一次新密码</label>
    <input type="password" name="new2" required minlength="8">
    <input type="hidden" name="csrf" value="<?= htmlspecialchars(csrf_token()) ?>">
    <input type="hidden" name="do" value="chpass">
    <button type="submit">保存新密码</button>
    <div class="hint">改密码不改变恢复码，所以永远不会把自己锁在门外。</div>
  </form>

  <form class="card" method="post" autocomplete="off"
        onsubmit="return confirm('重新生成后旧恢复码立刻作废，只能去 docker logs 里看新的。继续？');">
    <h2>恢复码</h2>
    <div class="hint" style="margin-top:0">
      恢复码每次容器启动都会自动换新，只保留最新一把，打印在 <code>docker logs</code> 里。
      随时可在宿主机查当前这把：<br>
      <code>docker exec ntpsrv php83 /html/cli.php recovery</code>
    </div>
    <label>当前密码（或恢复码）</label>
    <input type="password" name="pass" required>
    <input type="hidden" name="csrf" value="<?= htmlspecialchars(csrf_token()) ?>">
    <input type="hidden" name="do" value="newrecovery">
    <button class="ghost" type="submit">立即重新生成一把</button>
  </form>

  <div class="hint">
    <a href="index.php">← 返回面板</a> &nbsp;·&nbsp; <a href="logout.php">退出登录</a><br>
    版本 <?= htmlspecialchars($build['version']) ?>（<?= htmlspecialchars(substr((string) $build['commit'], 0, 8)) ?>）
  </div>
</div>
</body>
</html>
