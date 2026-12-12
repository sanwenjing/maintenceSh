<?php
require __DIR__ . '/lib.php';

boot_session();

// 接口一律要求已登录；写操作必须是 POST 且带 CSRF token
if (!auth_has_password() || !logged_in()) {
    json_out(['ok' => false, 'error' => '未登录', 'login' => true], 401);
}

$action = $_REQUEST['action'] ?? '';
$write  = ['add', 'del', 'toggle', 'prefer', 'settings', 'apply', 'chpass', 'newrecovery', 'settime', 'cleartime', 'policy'];

if (in_array($action, $write, true)) {
    if (($_SERVER['REQUEST_METHOD'] ?? 'GET') !== 'POST') {
        json_out(['ok' => false, 'error' => '写操作只接受 POST'], 405);
    }
    if (!csrf_ok()) {
        json_out(['ok' => false, 'error' => '页面已过期（CSRF 校验失败），请刷新后重试'], 403);
    }
}

try {
    switch ($action) {

        case 'state':
            $rows  = sources();
            $ipmap = ipmap_refresh();
            $owner = ip_owner($ipmap);
            $gate  = gate_state();
            $tr    = tracking();
            $tz    = tz_info();
            $off   = offset_state();
            $hostMs = microtime(true) * 1000.0;   // 保持浮点：1.8e12 在 armv7 的 32 位 int 里放不下
            json_out([
                'build'   => build_info(),
                'gate'    => $gate,
                'tracking' => $tr,
                'sources' => $rows,
                'ipmap'   => $ipmap,
                'upstreams' => upstreams(),
                'settings' => [
                    'allow'        => setting('allow'),
                    'gate_max_age' => setting('gate_max_age', '48'),
                    'failover_age' => setting('failover_age', '36'),
                    'policy'       => gate_policy(),
                    'holdoff'      => manual_holdoff(),
                    'max_abs'      => MANUAL_MAX_ABS,
                ],
                'offset'  => $off,
                'disk_free_mb' => disk_free_mb(),
                'csrf'    => csrf_token(),
                // 大屏用：对外"实际授时值" = 宿主时间 + 生效中的手动偏移
                'server_ms' => $hostMs + (int) round(($off['effective'] ? $off['delta'] : 0) * 1000),
                'host_ms'   => $hostMs,
                'tz'        => $tz['name'],
                'tz_offset' => $tz['offset'],
                'now'     => date('Y-m-d H:i:s'),
            ]);

        case 'add':
            $addr = trim($_POST['addr'] ?? '');
            $port = (int) ($_POST['port'] ?? 123);
            $note = trim($_POST['note'] ?? '');
            if (!preg_match('/^[A-Za-z0-9.\-:]+$/', $addr)) {
                json_out(['ok' => false, 'error' => '地址只能包含字母数字、点、横线、冒号'], 400);
            }
            $st = db()->prepare('INSERT INTO upstream (addr, port, prefer, enabled, note, created) VALUES (?,?,0,1,?,?)');
            $st->execute([$addr, ($port > 0 && $port < 65536) ? $port : 123, $note, time()]);
            json_out(['ok' => true, 'message' => apply_config(false)]);

        case 'del':
            $id = (int) ($_POST['id'] ?? 0);
            db()->prepare('DELETE FROM upstream WHERE id = ?')->execute([$id]);
            json_out(['ok' => true, 'message' => apply_config(false)]);

        case 'toggle':
            $id = (int) ($_POST['id'] ?? 0);
            $st = db()->prepare('UPDATE upstream SET enabled = 1 - enabled WHERE id = ?');
            $st->execute([$id]);
            json_out(['ok' => true, 'message' => apply_config(false)]);

        case 'prefer':
            $id = (int) ($_POST['id'] ?? 0);
            $st = db()->prepare('UPDATE upstream SET prefer = 1 - prefer WHERE id = ?');
            $st->execute([$id]);
            json_out(['ok' => true, 'message' => apply_config(false) . '（prefer 是强制优先，慎用：该源不可用时 chrony 仍会优先尝试它）']);

        case 'settings':
            $allow = trim($_POST['allow'] ?? '');
            $age   = (int) ($_POST['gate_max_age'] ?? 48);
            $fage  = (int) ($_POST['failover_age'] ?? 36);
            if ($age < 16 || $age > 600) {
                json_out(['ok' => false, 'error' => '门控阈值请取 16–600 秒'], 400);
            }
            if ($fage < 16 || $fage > 600) {
                json_out(['ok' => false, 'error' => '切换阈值请取 16–600 秒'], 400);
            }
            if ($fage >= $age) {
                json_out(['ok' => false, 'error' => '切换阈值要小于门控阈值，否则源还没被摘掉门就先关了'], 400);
            }
            foreach (explode(',', $allow) as $c) {
                $c = trim($c);
                if ($c !== '' && !preg_match('#^[0-9a-fA-F:.]+(/\d{1,3})?$#', $c)) {
                    json_out(['ok' => false, 'error' => "网段格式不对：{$c}"], 400);
                }
            }
            set_setting('allow', $allow);
            set_setting('gate_max_age', (string) $age);
            set_setting('failover_age', (string) $fage);
            if (isset($_POST['holdoff'])) {
                $h = (float) $_POST['holdoff'];
                if ($h >= 0 && $h <= 60) {
                    set_setting('manual_holdoff', (string) $h);
                }
            }
            json_out(['ok' => true, 'message' => apply_config(true) . '；阈值 5 秒内自动生效']);

        case 'test':
            $host = trim($_POST['host'] ?? '');
            $port = (int) ($_POST['port'] ?? 123);
            json_out(['ok' => true, 'result' => ntp_probe($host, $port ?: 123)]);

        case 'apply':
            json_out(['ok' => true, 'message' => apply_config(false)]);

        /* ---------- 授时策略：上游失联即停服 / 独立授时 ---------- */
        case 'policy':
            $p = (string) ($_POST['value'] ?? '');
            if (!in_array($p, ['strict', 'standalone'], true)) {
                json_out(['ok' => false, 'error' => '策略只能是 strict 或 standalone'], 400);
            }
            if ($p === 'standalone' && ($_POST['confirm'] ?? '') !== 'STANDALONE') {
                json_out(['ok' => false, 'error' => '切换到独立授时模式需要确认'], 400);
            }
            $msg = '';
            if ($p === 'strict') {
                // 切回严格模式：手动偏移必须清零，否则带着人为偏差永远对不上上游
                $o = manual_offset();
                if (abs($o['delta']) >= 0.0005) {
                    manual_clear('policy=strict');
                    $msg = '；手动校时已清零';
                }
            }
            set_setting('gate_policy', $p);
            $r = apply_policy();
            json_out(['ok' => true, 'message' => '策略已切换为 ' . $p . '（' . $r . '）' . $msg]);

        /* ---------- 手动校时：只改"对外授出去的时间" ---------- */
        case 'settime':
            if (gate_policy() !== 'standalone') {
                json_out(['ok' => false, 'error' => '只有独立授时模式下才能手动校时'], 400);
            }
            if (($_POST['confirm'] ?? '') !== '1') {
                json_out(['ok' => false, 'error' => '缺少确认'], 400);
            }
            $mode  = (string) ($_POST['mode'] ?? 'delta');
            $pin   = ($_POST['pin'] ?? '') === '1';
            $host  = microtime(true);

            if ($mode === 'absolute') {
                $raw = trim((string) ($_POST['datetime'] ?? ''));
                $tz  = new DateTimeZone(tz_info()['name']);
                $dt  = DateTime::createFromFormat('Y-m-d\TH:i:s', $raw, $tz);
                if (!$dt) {
                    $dt = DateTime::createFromFormat('Y-m-d H:i:s', $raw, $tz);
                }
                if (!$dt) {
                    json_out(['ok' => false, 'error' => '时间格式应为 2026-12-12 16:05:00'], 400);
                }
                $delta = $dt->getTimestamp() - $host;
            } else {
                $raw = trim((string) ($_POST['delta'] ?? ''));
                if (!preg_match('/^[+-]?\d+(\.\d+)?$/', $raw)) {
                    json_out(['ok' => false, 'error' => '偏差请填秒数，例如 +200 或 -12.5'], 400);
                }
                $delta = (float) $raw;
            }
            if (!is_finite($delta) || abs($delta) > MANUAL_MAX_ABS) {
                json_out(['ok' => false, 'error' => '偏移超过 ±24 小时，这种量级请直接改宿主系统时间'], 400);
            }
            manual_offset_save([
                'delta'       => round($delta, 3),
                'pin'         => $pin,
                'set_at'      => time(),
                'set_by'      => 'admin@' . current_ip(),
                'host_at_set' => $host,
                'mono_at_set' => mono_now(),
            ]);
            error_log(sprintf('[manual] %+.3fs set by admin@%s (pin=%s)', $delta, current_ip(), $pin ? '1' : '0'));
            json_out(['ok' => true,
                      'message' => sprintf('已保存：对外授时将偏移 %+.1f 秒。客户端在下一轮轮询后生效（通常 1 分钟内）', $delta),
                      'offset'  => offset_state()]);

        case 'cleartime':
            manual_clear('admin@' . current_ip());
            json_out(['ok' => true, 'message' => '手动偏移已清除，对外授时回到宿主时钟', 'offset' => offset_state()]);

        case 'chpass':
            $old = (string) ($_POST['old'] ?? '');
            $new = (string) ($_POST['new'] ?? '');
            if (strlen($new) < 8) {
                json_out(['ok' => false, 'error' => '新密码至少 8 位'], 400);
            }
            $v = auth_verify($old);
            if (!$v['ok']) {
                rl_note(false);
                json_out(['ok' => false, 'error' => '当前密码（或恢复码）不对'], 400);
            }
            $a = auth_load();
            $a['hash'] = password_hash($new, PASSWORD_DEFAULT);
            auth_save($a);
            // 恢复码保持不变：改密码不影响唯一退路
            json_out(['ok' => true, 'message' => '密码已更新（恢复码不变，仍可用 docker logs 里那一把登录）']);

        case 'newrecovery':
            $p = (string) ($_POST['pass'] ?? '');
            $v = auth_verify($p);
            if (!$v['ok']) {
                rl_note(false);
                json_out(['ok' => false, 'error' => '当前密码（或恢复码）不对'], 400);
            }
            $a = auth_load();
            $a['recovery'] = recovery_new();
            auth_save($a);
            error_log('[ntpsrv] 恢复码已重新生成：' . $a['recovery']);
            json_out(['ok' => true, 'recovery' => $a['recovery'],
                      'message' => '新恢复码已生成并写入 docker logs（只显示这一次）']);

        default:
            json_out(['ok' => false, 'error' => '未知动作'], 400);
    }
} catch (Throwable $ex) {
    json_out(['ok' => false, 'error' => $ex->getMessage()], 500);
}
