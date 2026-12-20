<?php
declare(strict_types=1);
require __DIR__ . '/lib.php';

header('Content-Type: application/json; charset=utf-8');
header('X-Content-Type-Options: nosniff');
header('Cache-Control: no-store');

session_start([
    'cookie_httponly' => true,
    'cookie_samesite' => 'Lax',
]);

$action = (string)($_GET['action'] ?? '');
$method = $_SERVER['REQUEST_METHOD'];

function body(): array
{
    $raw = file_get_contents('php://input');
    if ($raw === false || $raw === '') {
        return [];
    }
    $j = json_decode($raw, true);
    return is_array($j) ? $j : [];
}

function ok(array $data = []): void
{
    echo json_encode(['ok' => true] + $data, JSON_UNESCAPED_UNICODE);
    exit;
}

function fail(string $msg, int $code = 400): void
{
    http_response_code($code);
    echo json_encode(['ok' => false, 'error' => $msg], JSON_UNESCAPED_UNICODE);
    exit;
}

function need(array $b, string $k): string
{
    $v = isset($b[$k]) ? trim((string)$b[$k]) : '';
    if ($v === '') {
        throw new InvalidArgumentException("参数 $k 不能为空");
    }
    return $v;
}

const ACL_TYPES = [
    'publishClientSend', 'publishClientReceive',
    'subscribeLiteral', 'subscribePattern',
    'unsubscribeLiteral', 'unsubscribePattern',
];

try {
    switch ($action) {

        case 'session':
            ok([
                'logged_in' => !empty($_SESSION['user']),
                'user'      => $_SESSION['user'] ?? null,
                'csrf'      => !empty($_SESSION['user']) ? csrf_token() : null,
                'need_captcha' => login_fails(client_ip()) >= 1,
                'build'     => build_info(),
            ]);

        case 'captcha':
            // 不要求登录：登录框在没登录时就要能拉图
            render_captcha();
            exit;

        case 'login':
            if ($method !== 'POST') {
                fail('需要 POST', 405);
            }
            $b = body();
            $u = (string)($b['user'] ?? '');
            $p = (string)($b['pass'] ?? '');
            $ip = client_ip();

            $expectUser = panel_user();
            $expectPass = admin_pass();
            if ($expectPass === '') {
                fail('镜像内没有可用的管理员密码，请设置 PANEL_PASS 后重启容器', 500);
            }

            // 输错过的 IP 一律先过验证码
            if (login_fails($ip) >= 1) {
                $given  = strtoupper(trim((string)($b['captcha'] ?? '')));
                $expect = (string)($_SESSION['captcha'] ?? '');
                $at     = (int)($_SESSION['captcha_at'] ?? 0);
                // 一次性：不管对错都作废，防止同一张图被重复试
                unset($_SESSION['captcha'], $_SESSION['captcha_at']);

                if ($given === '' || $expect === '' || !hash_equals(strtoupper($expect), $given)
                    || (time() - $at) > CAPTCHA_TTL) {
                    login_fail_inc($ip);
                    audit('login.captcha_fail', 'ip=' . $ip);
                    echo json_encode([
                        'ok' => false,
                        'error' => '验证码不对或已过期，换一张再试',
                        'need_captcha' => true,
                    ], JSON_UNESCAPED_UNICODE);
                    exit;
                }
            }

            if (!hash_equals($expectUser, $u) || !hash_equals($expectPass, $p)) {
                usleep(800000);
                login_fail_inc($ip);
                audit('login.fail', 'ip=' . $ip . ' user=' . substr($u, 0, 40));
                echo json_encode([
                    'ok' => false,
                    'error' => '用户名或密码不对',
                    'need_captcha' => true,
                ], JSON_UNESCAPED_UNICODE);
                exit;
            }

            // 成功才清零：下次登录又回到免验证码
            login_fail_reset($ip);
            session_regenerate_id(true);
            $_SESSION['user'] = $u;
            $_SESSION['csrf'] = bin2hex(random_bytes(16));
            audit('login.ok', 'ip=' . $ip);
            ok(['csrf' => $_SESSION['csrf']]);

        case 'logout':
            audit('logout');
            $_SESSION = [];
            session_destroy();
            ok();

        case 'overview':
            require_login();
            $snap = sys_snapshot();
            $snap['online'] = online_clients();
            $snap['build'] = build_info();
            ok($snap);

        case 'clients':
            require_login();
            $clients = list_clients();
            $online = online_clients();
            // 在线记录的键是 clientid，但用户往往没设 clientid，
            // 真正能对上人的是日志里的 u'username'
            $byUser = [];
            $byCid = [];
            foreach ($online as $o) {
                if (!empty($o['username'])) {
                    $byUser[$o['username']] = $o;
                }
                if (!empty($o['clientid'])) {
                    $byCid[$o['clientid']] = $o;
                }
            }
            foreach ($clients as &$c) {
                $hit = $byUser[$c['username']] ?? null;
                if ($hit === null && $c['clientid'] !== '') {
                    $hit = $byCid[$c['clientid']] ?? null;
                }
                $c['online'] = $hit !== null;
                $c['ip'] = $hit['ip'] ?? '';
            }
            unset($c);
            ok(['clients' => $clients]);

        case 'client.create':
            require_login();
            if ($method !== 'POST') fail('需要 POST', 405);
            check_csrf();
            $b = body();
            $args = [need($b, 'username')];
            if (!empty($b['clientid'])) {
                $args[] = '-i';
                $args[] = (string)$b['clientid'];
            }
            if (!empty($b['password'])) {
                $args[] = '-p';
                $args[] = (string)$b['password'];
            }
            $out = ctrl_ok('createClient', $args);
            audit('client.create', $args[0]);
            ok(['message' => $out]);

        case 'client.password':
            require_login();
            if ($method !== 'POST') fail('需要 POST', 405);
            check_csrf();
            $b = body();
            $u = need($b, 'username');
            $p = need($b, 'password');
            if ($u === panel_user()) {
                // 0.2 永久修的坑：dynsec 里的密码和 admin.secret（面板登录 + 健康检查用）必须同步。
                // 而且改「自己」的密码时，dynsec 会把同用户名的连接全踢掉（含 mosquitto_ctrl 自己），
                // CLI 收不到回执，要等 ~10s 才以 0 退出 —— 0.1 用 10s 超时把它判成失败（exit 124），
                // 其实 dynsec 早已改完，secret 没跟着改 → 面板锁死。所以这里：
                //   1) 超时放宽到 20s，不看退出码；
                //   2) 用新密码真认证一次（getClient）来证明改成功了；
                //   3) 再写 admin.secret；写失败就用新密码把 dynsec 改回旧值。
                $old = admin_pass();
                [$code, $out] = ctrl('setClientPassword', [$u, $p], 20);
                [$vcode] = ctrl('getClient', [$u], 10, $p);
                if ($vcode !== 0) {
                    fail('修改管理员密码没有生效（新密码认证不通过）：' . $out, 500);
                }
                $w = @file_put_contents(SECRET_FILE, $p);
                if ($w === false || trim((string)@file_get_contents(SECRET_FILE)) !== $p) {
                    ctrl('setClientPassword', [$u, $old], 20, $p);
                    [$vc2] = ctrl('getClient', [$u], 10, $old);
                    fail($vc2 === 0
                        ? '写入 admin.secret 失败，已回滚为原密码（新密码未生效）'
                        : '写入 admin.secret 失败且回滚未确认，请进容器检查 admin.secret 与 dynsec', 500);
                }
                audit('client.password', $u . ' (同步 admin.secret)');
                ok(['message' => "已修改面板管理员密码并同步写入 admin.secret（改自己的密码时 broker 会踢掉管理连接，耗时约 10 秒属正常）"]);
            }
            $out = ctrl_ok('setClientPassword', [$u, $p]);
            audit('client.password', $u);
            ok(['message' => $out]);

        case 'client.enable':
        case 'client.disable':
        case 'client.delete':
            require_login();
            if ($method !== 'POST') fail('需要 POST', 405);
            check_csrf();
            $b = body();
            $u = need($b, 'username');
            if ($u === panel_user() && $action !== 'client.enable') {
                fail('面板管理员账号 ' . $u . ' 不能' . ($action === 'client.delete' ? '删除' : '禁用') . '，否则面板会锁死');
            }
            $map = [
                'client.enable'  => 'enableClient',
                'client.disable' => 'disableClient',
                'client.delete'  => 'deleteClient',
            ];
            $out = ctrl_ok($map[$action], [$u]);
            audit($action, $u);
            ok(['message' => $out]);

        case 'client.addrole':
        case 'client.removerole':
            require_login();
            if ($method !== 'POST') fail('需要 POST', 405);
            check_csrf();
            $b = body();
            $u = need($b, 'username');
            $r = need($b, 'rolename');
            if ($action === 'client.removerole' && $u === panel_user() && $r === panel_user()) {
                fail('不能移除面板管理员账号 ' . $u . ' 的 ' . $r . ' 角色，否则面板会锁死');
            }
            $sub = $action === 'client.addrole' ? 'addClientRole' : 'removeClientRole';
            $out = ctrl_ok($sub, [$u, $r]);
            audit($action, "$u -> $r");
            ok(['message' => $out]);

        case 'roles':
            require_login();
            ok(['roles' => list_roles()]);

        case 'role.create':
            require_login();
            if ($method !== 'POST') fail('需要 POST', 405);
            check_csrf();
            $b = body();
            $r = need($b, 'rolename');
            $out = ctrl_ok('createRole', [$r]);
            audit('role.create', $r);
            ok(['message' => $out]);

        case 'role.delete':
            require_login();
            if ($method !== 'POST') fail('需要 POST', 405);
            check_csrf();
            $b = body();
            $r = need($b, 'rolename');
            if ($r === panel_user()) {
                fail('这是面板管理员角色 ' . $r . '，不能删除');
            }
            $out = ctrl_ok('deleteRole', [$r]);
            audit('role.delete', $r);
            ok(['message' => $out]);

        case 'role.acl.add':
        case 'role.acl.remove':
            require_login();
            if ($method !== 'POST') fail('需要 POST', 405);
            check_csrf();
            $b = body();
            $r = need($b, 'rolename');
            $type = need($b, 'acltype');
            $topic = need($b, 'topic');
            $access = need($b, 'access');
            if (!in_array($type, ACL_TYPES, true)) {
                fail('acltype 不在允许范围内');
            }
            if (!in_array($access, ['allow', 'deny'], true)) {
                fail('access 只能是 allow 或 deny');
            }
            if ($action === 'role.acl.remove' && $r === panel_user()) {
                fail('面板管理员角色 ' . $r . ' 的 ACL 不允许删除（删了 $CONTROL 权限会把面板锁死）；要加可以加');
            }
            $sub = $action === 'role.acl.add' ? 'addRoleACL' : 'removeRoleACL';
            $out = ctrl_ok($sub, [$r, $type, $topic, $access]);
            audit($action, "$r $type $topic $access");
            ok(['message' => $out]);

        case 'pub':
            require_login();
            if ($method !== 'POST') fail('需要 POST', 405);
            check_csrf();
            $b = body();
            $topic = need($b, 'topic');
            $payload = (string)($b['payload'] ?? '');
            $args = ['-h', MQTT_HOST, '-p', (string)MQTT_PORT,
                     '-u', panel_user(), '-P', admin_pass(),
                     '-t', $topic, '-m', $payload];
            if (!empty($b['retain'])) $args[] = '-r';
            $qos = (int)($b['qos'] ?? 0);
            if ($qos >= 1 && $qos <= 2) { $args[] = '-q'; $args[] = (string)$qos; }
            [$code, $out] = run_cmd('/usr/bin/mosquitto_pub', $args, 8);
            if ($code !== 0) {
                fail($out !== '' ? $out : "发布失败(exit $code)", 502);
            }
            audit('pub', "$topic (" . strlen($payload) . "B)");
            ok(['message' => '已发送']);

        case 'logs':
            require_login();
            $filter = trim((string)($_GET['filter'] ?? ''));
            $lines = tail_log((int)($_GET['lines'] ?? 200), $filter);
            ok(['lines' => $lines]);

        case 'settings':
            require_login();
            ok(['log_to_disk' => log_to_disk_enabled()]);

        case 'settings.log_to_disk':
            // 日志写盘总开关：默认关（broker 日志只留内存）；开了 entrypoint 的 logsync
            // 才把内存日志增量镜像到 /mosquitto/log/mosquitto.log（20MB 封顶）
            require_login();
            if ($method !== 'POST') fail('需要 POST', 405);
            check_csrf();
            $b = body();
            $on = !empty($b['enabled']);
            if (!set_log_to_disk($on)) {
                fail('写入日志开关状态失败（' . LOGSWITCH_FILE . '）', 500);
            }
            audit('settings.log_to_disk', $on ? 'on' : 'off');
            ok(['log_to_disk' => $on]);

        case 'audit':
            require_login();
            ok(['rows' => audit_list((int)($_GET['limit'] ?? 100))]);

        case 'stream':
            // SSE：不走 JSON 头，单独处理
            require_login();
            $topic = trim((string)($_GET['topic'] ?? ''));
            if ($topic === '') {
                fail('topic 不能为空');
            }
            // 必须立刻释放 session 锁：SSE 是长连接，不释放的话同一浏览器的
            // 其它请求会全部堵在 session_start() 上（实测把这个面板卡死过）
            audit('stream', $topic);
            session_write_close();

            header('Content-Type: text/event-stream; charset=utf-8');
            header('Cache-Control: no-cache');
            header('X-Accel-Buffering: no');
            while (ob_get_level() > 0) {
                @ob_end_flush();
            }
            set_time_limit(0);
            ignore_user_abort(true);

            $cmd = '/usr/bin/mosquitto_sub -h ' . escapeshellarg(MQTT_HOST)
                 . ' -p ' . MQTT_PORT
                 . ' -u ' . escapeshellarg(panel_user())
                 . ' -P ' . escapeshellarg(admin_pass())
                 . ' -t ' . escapeshellarg($topic)
                 . ' -v 2>&1';
            echo ": connected\n\n";
            flush();

            $fp = @popen($cmd, 'r');
            if ($fp === false) {
                echo 'data: ' . json_encode(['line' => '无法启动 mosquitto_sub'], JSON_UNESCAPED_UNICODE) . "\n\n";
                flush();
                exit;
            }
            stream_set_blocking($fp, false);
            $n = 0;
            while (true) {
                $line = fgets($fp);
                if ($line !== false && $line !== '') {
                    echo 'data: ' . json_encode(['line' => rtrim($line)], JSON_UNESCAPED_UNICODE) . "\n\n";
                    flush();
                    if (++$n > 5000) {
                        break;
                    }
                }
                if (connection_aborted() || feof($fp)) {
                    break;
                }
                usleep(100000);
            }
            pclose($fp);
            exit;

        default:
            fail('未知 action', 404);
    }
} catch (InvalidArgumentException $e) {
    fail($e->getMessage(), 400);
} catch (RuntimeException $e) {
    fail($e->getMessage(), 502);
} catch (Throwable $e) {
    error_log('panel error: ' . $e->getMessage());
    fail('服务端异常：' . $e->getMessage(), 500);
}
