<?php
declare(strict_types=1);
/**
 * mosquitto-panel 公共库
 *
 * 所有 broker 操作都走 mosquitto_ctrl / mosquitto_sub / mosquitto_pub 子进程，
 * 不引 PHP 的 MQTT 扩展（内网源没有 pecl-mosquitto，跨版本编译风险不值得）。
 */

const MQTT_HOST   = '127.0.0.1';
const MQTT_PORT   = 1883;
const SECRET_FILE = '/mosquitto/data/admin.secret';
// 0.2：broker 日志只写内存文件（tmpfs），面板「日志」页读它；开关打开时 entrypoint 的
// logsync 循环才把它增量镜像到 /mosquitto/log/mosquitto.log
const LOG_FILE    = '/dev/shm/mosquitto.log';
const LOGSWITCH_FILE = '/var/lib/mosquitto-panel/logging.enabled';
const STATE_DIR   = '/var/lib/mosquitto-panel';
const AUDIT_DB    = STATE_DIR . '/audit.sqlite3';
// $SYS 缓存也放内存（默认 5 秒一写，没必要磨闪存）
const SYS_CACHE   = '/dev/shm/mosquitto-panel-sys.json';
const SYS_TTL     = 3;

/** 日志写盘总开关（默认关）。状态文件由 entrypoint 的 logsync 循环读取 */
function log_to_disk_enabled(): bool
{
    return is_file(LOGSWITCH_FILE) && trim((string)@file_get_contents(LOGSWITCH_FILE)) === '1';
}

function set_log_to_disk(bool $on): bool
{
    if (!is_dir(STATE_DIR)) {
        @mkdir(STATE_DIR, 0750, true);
    }
    return @file_put_contents(LOGSWITCH_FILE, $on ? "1\n" : "0\n") !== false;
}

function panel_user(): string
{
    $u = getenv('PANEL_USER');
    return ($u !== false && $u !== '') ? $u : 'admin';
}

function admin_pass(): string
{
    static $pass = null;
    if ($pass === null) {
        $pass = is_readable(SECRET_FILE) ? trim((string)file_get_contents(SECRET_FILE)) : '';
        if ($pass === '' && getenv('PANEL_PASS')) {
            $pass = (string)getenv('PANEL_PASS');
        }
    }
    return $pass;
}

/**
 * 跑一个命令，合并 stderr 到 stdout，带超时。
 * @return array{0:int,1:string} [exit code, output]
 */
function run_cmd(string $bin, array $args, int $timeout = 10): array
{
    $cmd = $bin;
    foreach ($args as $a) {
        $cmd .= ' ' . escapeshellarg((string)$a);
    }
    $cmd .= ' 2>&1';

    $proc = @proc_open($cmd, [1 => ['pipe', 'w']], $pipes);
    if (!is_resource($proc)) {
        return [127, 'proc_open 失败'];
    }
    stream_set_blocking($pipes[1], false);

    $out = '';
    $start = microtime(true);
    $code = 0;
    while (true) {
        $chunk = stream_get_contents($pipes[1]);
        if ($chunk !== false) {
            $out .= $chunk;
        }
        $st = proc_get_status($proc);
        if (!$st['running']) {
            $code = (int)$st['exitcode'];
            break;
        }
        if (microtime(true) - $start > $timeout) {
            proc_terminate($proc, 9);
            $code = 124;
            break;
        }
        usleep(20000);
    }
    $tail = stream_get_contents($pipes[1]);
    if ($tail !== false) {
        $out .= $tail;
    }
    fclose($pipes[1]);
    proc_close($proc);
    return [$code, trim($out)];
}

/**
 * mosquitto_ctrl dynsec 封装，自动过滤"未加密"警告。
 * $pass 只在 admin 改密码的回滚路径里显式传（那时 admin_pass() 已不是 broker 认的密码）。
 */
function ctrl(string $sub, array $args = [], int $timeout = 10, ?string $pass = null): array
{
    $base = ['-h', MQTT_HOST, '-p', (string)MQTT_PORT, '-u', panel_user(), '-P', $pass ?? admin_pass(), 'dynsec', $sub];
    [$code, $out] = run_cmd('/usr/bin/mosquitto_ctrl', array_merge($base, $args), $timeout);

    $lines = [];
    foreach (explode("\n", $out) as $l) {
        $l = rtrim($l);
        if ($l === '') {
            continue;
        }
        if (strpos($l, 'Warning: You are running mosquitto_ctrl') !== false) {
            continue;
        }
        if (strpos($l, 'This means all of the configuration changes') !== false) {
            continue;
        }
        if (strpos($l, 'https://mosquitto.org/man/mosquitto_ctrl') !== false) {
            continue;
        }
        $lines[] = $l;
    }
    return [$code, implode("\n", $lines)];
}

function ctrl_ok(string $sub, array $args = []): string
{
    [$code, $out] = ctrl($sub, $args);
    if ($code !== 0) {
        throw new RuntimeException($out !== '' ? $out : "dynsec $sub 失败(exit $code)");
    }
    if (stripos($out, 'Error') !== false || stripos($out, 'not recognised') !== false) {
        throw new RuntimeException($out);
    }
    return $out;
}

/** 解析 getClient 的键值输出 */
function parse_client(string $raw): array
{
    $c = ['username' => '', 'clientid' => '', 'textname' => '', 'roles' => [], 'disabled' => false, 'raw' => $raw];
    foreach (explode("\n", $raw) as $line) {
        if (preg_match('/^(Username|Clientid|Textname|Disabled|Roles):\s*(.*)$/', $line, $m)) {
            $key = strtolower($m[1]);
            $val = trim($m[2]);
            if ($key === 'roles') {
                if ($val !== '') {
                    foreach (preg_split('/,\s*/', $val) as $r) {
                        if (preg_match('/^(\S+)/', $r, $rm)) {
                            $c['roles'][] = $rm[1];
                        }
                    }
                }
            } elseif ($key === 'disabled') {
                $c['disabled'] = ($val === 'true' || $val === '1');
            } else {
                $c[$key] = $val;
            }
            continue;
        }
        // Roles 换行列出时的续行
        if (preg_match('/^\s+(\S+) \(priority: \d+\)$/', $line, $m)) {
            $c['roles'][] = $m[1];
        }
    }
    return $c;
}

/** 解析 getRole 的键值 + ACL 行 */
function parse_role(string $raw): array
{
    $r = ['rolename' => '', 'acls' => [], 'raw' => $raw];
    $aclTypes = '(publishClientSend|publishClientReceive|subscribeLiteral|subscribePattern|unsubscribeLiteral|unsubscribePattern)';
    foreach (explode("\n", $raw) as $line) {
        if (preg_match('/^Rolename:\s*(.*)$/', $line, $m)) {
            $r['rolename'] = trim($m[1]);
            continue;
        }
        if (preg_match('/^\s*' . $aclTypes . '\s*:\s*(allow|deny)\s*:\s*(.*?)\s*\(priority:\s*(\d+)\)/', $line, $m)) {
            $r['acls'][] = [
                'acltype'  => $m[1],
                'access'   => $m[2],
                'topic'    => $m[3],
                'priority' => (int)$m[4],
            ];
        }
    }
    return $r;
}

function list_clients(int $limit = 60): array
{
    [$code, $out] = ctrl('listClients', [(string)$limit, '0']);
    if ($code !== 0) {
        throw new RuntimeException($out !== '' ? $out : 'listClients 失败');
    }
    $names = [];
    foreach (explode("\n", $out) as $l) {
        $l = trim($l);
        if ($l === '') {
            continue;
        }
        $names[] = $l;
    }
    $result = [];
    foreach ($names as $n) {
        [, $raw] = ctrl('getClient', [$n]);
        $result[] = parse_client($raw);
    }
    return $result;
}

function list_roles(): array
{
    [$code, $out] = ctrl('listRoles', ['200', '0']);
    if ($code !== 0) {
        throw new RuntimeException($out !== '' ? $out : 'listRoles 失败');
    }
    $roles = [];
    foreach (explode("\n", $out) as $l) {
        $l = trim($l);
        if ($l === '') {
            continue;
        }
        [, $raw] = ctrl('getRole', [$l]);
        $roles[] = parse_role($raw);
    }
    return $roles;
}

/**
 * $SYS 快照。mosquitto 的 $SYS 不是 retained，必须订阅等它推送，
 * sys_interval 设成 1 秒，这里采样 2 秒，结果缓存 3 秒，避免每个请求都等。
 */
function sys_snapshot(): array
{
    if (is_file(SYS_CACHE) && (time() - filemtime(SYS_CACHE)) < SYS_TTL) {
        $cached = json_decode((string)file_get_contents(SYS_CACHE), true);
        if (is_array($cached)) {
            return $cached;
        }
    }

    $args = ['-h', MQTT_HOST, '-p', (string)MQTT_PORT, '-u', panel_user(), '-P', admin_pass(),
             '-t', '$SYS/#', '-v', '-W', '2'];
    [$code, $out] = run_cmd('/usr/bin/mosquitto_sub', $args, 6);

    $map = [];
    // mosquitto 的 $SYS 里有 topic 名本身带空格的情况（retained messages/count），
    // 不能简单按第一个空格切分，否则值会被切碎、retained 永远显示 0。
    $spaced = ['broker/retained messages/count'];
    foreach (explode("\n", $out) as $line) {
        $line = rtrim($line);
        if (strpos($line, '$SYS/') !== 0) {
            continue;
        }
        $rest = substr($line, 5);
        $done = false;
        foreach ($spaced as $t) {
            if (strpos($rest, $t . ' ') === 0) {
                $map[$t] = substr($rest, strlen($t) + 1);
                $done = true;
                break;
            }
        }
        if ($done) {
            continue;
        }
        $p = strpos($rest, ' ');
        if ($p === false) {
            continue;
        }
        $map[substr($rest, 0, $p)] = substr($rest, $p + 1);
    }

    $snap = [
        'ok'        => $map !== [],
        'version'   => $map['broker/version'] ?? '',
        'uptime'    => $map['broker/uptime'] ?? '',
        'connected' => (int)($map['broker/clients/connected'] ?? 0),
        'total'     => (int)($map['broker/clients/total'] ?? 0),
        'subscriptions' => (int)($map['broker/subscriptions/count'] ?? 0),
        'retained'  => (int)($map['broker/retained messages/count'] ?? 0),
        'rx_msg'    => (int)($map['broker/messages/received'] ?? 0),
        'tx_msg'    => (int)($map['broker/messages/sent'] ?? 0),
        'rx_bytes'  => (int)($map['broker/bytes/received'] ?? 0),
        'tx_bytes'  => (int)($map['broker/bytes/sent'] ?? 0),
        'rx_rate'   => (float)($map['broker/load/messages/received/1min'] ?? 0),
        'tx_rate'   => (float)($map['broker/load/messages/sent/1min'] ?? 0),
        'publish_dropped' => (int)($map['broker/publish/messages/dropped'] ?? 0),
        'at'        => date('H:i:s'),
        'raw'       => $map,
    ];

    if (@file_put_contents(SYS_CACHE, json_encode($snap, JSON_UNESCAPED_UNICODE)) === false) {
        // 缓存写不了不影响功能，只是每次都要重新采样
    }
    return $snap;
}

/**
 * 在线客户端：mosquitto 2.x 的 $SYS 只给计数，不给明细。
 * 从日志尾部把 "New client connected" / "disconnected" 配对，
 * 得到的是"最近这段日志里仍然在线"的近似值——这个局限写进 readme 了。
 */
function online_clients(int $maxBytes = 400000): array
{
    if (!is_readable(LOG_FILE)) {
        return [];
    }
    $size = filesize(LOG_FILE) ?: 0;
    $fh = fopen(LOG_FILE, 'rb');
    if ($fh === false) {
        return [];
    }
    if ($size > $maxBytes) {
        fseek($fh, -$maxBytes, SEEK_END);
        fgets($fh); // 丢掉半行
    }
    $alive = [];
    while (($line = fgets($fh)) !== false) {
        // broker 重启后，之前那些连接早已失效，日志里的 connect 记录会累积成假的"在线"。
        // 遇到一次启动标记就清空重来，只统计本次运行以来的连接。
        if (strpos($line, 'mosquitto version') !== false && strpos($line, 'starting') !== false) {
            $alive = [];
            continue;
        }
        if (preg_match('/New client connected from (\S+):(\d+) as (\S+) \((.*?)\)\./', $line, $m)) {
            $uname = '';
            if (preg_match("/u'([^']*)'/", $m[4], $um)) {
                $uname = $um[1];
            }
            $alive[$m[3]] = [
                'clientid' => $m[3],
                'username' => $uname,
                'ip'       => $m[1],
                'port'     => $m[2],
                'meta'     => $m[4],
            ];
            continue;
        }
        if (preg_match('/Client (\S+) (?:disconnected|closed its connection)\./', $line, $m)) {
            unset($alive[$m[1]]);
            continue;
        }
        if (preg_match('/Client (\S+) already connected, closing old connection\./', $line, $m)) {
            // 旧连接被顶掉，新连接的 New client connected 行通常紧随其后
            continue;
        }
    }
    fclose($fh);
    return array_values($alive);
}

function tail_log(int $lines = 200, string $filter = ''): array
{
    if (!is_readable(LOG_FILE)) {
        return [];
    }
    $size = filesize(LOG_FILE) ?: 0;
    $fh = fopen(LOG_FILE, 'rb');
    if ($fh === false) {
        return [];
    }
    $read = min($size, 300000);
    if ($read > 0) {
        fseek($fh, -$read, SEEK_END);
    }
    $buf = (string)stream_get_contents($fh);
    fclose($fh);

    $all = explode("\n", $buf);
    if ($read < $size) {
        array_shift($all); // 首行可能被截断
    }
    $out = [];
    foreach ($all as $l) {
        if ($l === '') {
            continue;
        }
        if ($filter !== '' && stripos($l, $filter) === false) {
            continue;
        }
        $out[] = $l;
    }
    return array_slice($out, -$lines);
}

// ------------------------------------------------------------------ 审计
function audit_db(): PDO
{
    if (!is_dir(STATE_DIR)) {
        @mkdir(STATE_DIR, 0750, true);
    }
    static $pdo = null;
    if ($pdo === null) {
        $pdo = new PDO('sqlite:' . AUDIT_DB, null, null, [
            PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
        ]);
        $pdo->exec('CREATE TABLE IF NOT EXISTS audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            actor TEXT NOT NULL,
            action TEXT NOT NULL,
            detail TEXT NOT NULL
        )');
        // 登录失败计数按 IP 累计：清 cookie 也逃不掉，输错一次就得上验证码
        $pdo->exec('CREATE TABLE IF NOT EXISTS login_throttle (
            ip TEXT PRIMARY KEY,
            fails INTEGER NOT NULL DEFAULT 0,
            updated INTEGER NOT NULL
        )');
    }
    return $pdo;
}

function audit(string $action, string $detail = ''): void
{
    try {
        $st = audit_db()->prepare('INSERT INTO audit (ts, actor, action, detail) VALUES (?,?,?,?)');
        $st->execute([date('Y-m-d H:i:s'), $_SESSION['user'] ?? '-', $action, $detail]);
    } catch (Throwable $e) {
        // 审计失败不阻断业务
    }
}

function audit_list(int $limit = 100): array
{
    try {
        $st = audit_db()->query('SELECT ts, actor, action, detail FROM audit ORDER BY id DESC LIMIT ' . max(1, min($limit, 500)));
        return $st->fetchAll(PDO::FETCH_ASSOC);
    } catch (Throwable $e) {
        return [];
    }
}

function build_info(): array
{
    $raw = @file_get_contents('/etc/mosquitto-panel-build.json');
    $j = $raw ? json_decode($raw, true) : null;
    return is_array($j) ? $j : ['build' => 'dev', 'commit' => 'unknown'];
}

// ------------------------------------------------------------------ 登录防暴力
// 策略：第一次登录不要验证码；一旦输错，该 IP 后续每次都要验证码，
//       直到有一次完整登录成功才清零、回到免验证码。
const CAPTCHA_TTL = 300;

function client_ip(): string
{
    $ip = $_SERVER['REMOTE_ADDR'] ?? '';
    return $ip !== '' ? $ip : 'unknown';
}

function login_fails(string $ip): int
{
    try {
        $st = audit_db()->prepare('SELECT fails FROM login_throttle WHERE ip = ?');
        $st->execute([$ip]);
        $v = $st->fetchColumn();
        return $v === false ? 0 : (int)$v;
    } catch (Throwable $e) {
        // 计数读不出来时不能装没事：否则验证码策略静默失效
        error_log('[panel] login_fails: ' . $e->getMessage());
        return 0;
    }
}

function login_fail_inc(string $ip): void
{
    try {
        $st = audit_db()->prepare(
            'INSERT INTO login_throttle (ip, fails, updated) VALUES (?, 1, ?)
             ON CONFLICT(ip) DO UPDATE SET fails = fails + 1, updated = excluded.updated'
        );
        $st->execute([$ip, time()]);
    } catch (Throwable $e) {
        error_log('[panel] login_fail_inc: ' . $e->getMessage());
    }
}

function login_fail_reset(string $ip): void
{
    try {
        audit_db()->prepare('DELETE FROM login_throttle WHERE ip = ?')->execute([$ip]);
    } catch (Throwable $e) {
        error_log('[panel] login_fail_reset: ' . $e->getMessage());
    }
}

/**
 * 输出一张验证码（SVG，7 段数码管风格）。
 *
 * 为什么不用 GD：php83-gd 本体只有 380KB，但它依赖 libXpm(X11) 和 libavif(libaom)，
 * 一装就把镜像从 35MB 顶到 58MB —— 为一张 150x44 的图不值得。
 * 这里用纯字符串拼 SVG，零依赖；答案是画出来的矩形，不含 <text> 节点，
 * 所以响应里读不到明文。
 */
function render_captcha(): void
{
    $len = 6;
    $code = '';
    for ($i = 0; $i < $len; $i++) {
        $code .= (string)random_int(0, 9);
    }
    $_SESSION['captcha'] = $code;
    $_SESSION['captcha_at'] = time();

    header('Content-Type: image/svg+xml; charset=utf-8');
    header('Cache-Control: no-store, no-cache, must-revalidate');
    header('Pragma: no-cache');

    // 7 段映射
    $map = [
        '0' => ['a', 'b', 'c', 'd', 'e', 'f'],
        '1' => ['b', 'c'],
        '2' => ['a', 'b', 'g', 'e', 'd'],
        '3' => ['a', 'b', 'g', 'c', 'd'],
        '4' => ['f', 'g', 'b', 'c'],
        '5' => ['a', 'f', 'g', 'c', 'd'],
        '6' => ['a', 'f', 'g', 'e', 'c', 'd'],
        '7' => ['a', 'b', 'c'],
        '8' => ['a', 'b', 'c', 'd', 'e', 'f', 'g'],
        '9' => ['a', 'b', 'c', 'd', 'f', 'g'],
    ];
    // 每段相对字符左上角的矩形 x,y,w,h（字符占 17x29）
    $seg = [
        'a' => [2, 0, 13, 3],
        'b' => [15, 2, 3, 12],
        'c' => [15, 15, 3, 12],
        'd' => [2, 26, 13, 3],
        'e' => [0, 15, 3, 12],
        'f' => [0, 2, 3, 12],
        'g' => [2, 13, 13, 3],
    ];

    // 右边留 13px 余量：字符各自 rotate/scale 后最右会甩出 3~4px，
    // 之前画布卡到 140，末位数字被裁掉半个。
    $w = 146;
    $h = 48;
    $cw = 22;   // 字符步进
    $x0 = 6;
    $y0 = 9;

    $out = [];
    $out[] = '<svg xmlns="http://www.w3.org/2000/svg" width="' . $w . '" height="' . $h . '" viewBox="0 0 ' . $w . ' ' . $h . '">';
    $out[] = '<rect width="100%" height="100%" fill="#1a212c"/>';

    // 噪点
    for ($i = 0; $i < 70; $i++) {
        $out[] = sprintf('<rect x="%d" y="%d" width="1" height="1" fill="#%02x%02x%02x"/>',
            random_int(0, $w - 1), random_int(0, $h - 1),
            random_int(50, 95), random_int(50, 95), random_int(50, 95));
    }
    // 干扰线
    for ($i = 0; $i < 3; $i++) {
        $out[] = sprintf('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="#%02x%02x%02x" stroke-width="1"/>',
            random_int(0, 20), random_int(0, $h), random_int($w - 20, $w), random_int(0, $h),
            random_int(55, 100), random_int(55, 100), random_int(55, 100));
    }

    // 整组轻微倾斜，避免横平竖直被模板匹配。
    // 角度控制在小范围：字符区宽约 126px，倾 6° 上下会各多吃 6px，超出画布被裁掉。
    $angle = random_int(-25, 25) / 10;
    $out[] = '<g transform="rotate(' . $angle . ' ' . ($w / 2) . ' ' . ($h / 2) . ')">';

    // 每个字符再各自 rotate + scale：字符间的倾斜方向、大小、基线都不一致，
    // 整行就不是"等距方块阵列"了，模板匹配和按列切分都失效。
    // transform 从左往右是"最后作用"，所以缩放那段的顺序要倒着写，才能绕字符中心缩放。
    for ($i = 0; $i < $len; $i++) {
        $ch = $code[$i];
        $cx = $x0 + $i * $cw + random_int(-1, 1);
        $cy = $y0 + random_int(-3, 3);
        $a  = random_int(-50, 50) / 10;      // 每字 ±5°
        $sc = random_int(93, 105) / 100;     // 每字 0.93~1.05
        $color = sprintf('#%02x%02x%02x', random_int(150, 255), random_int(150, 255), random_int(150, 255));
        $out[] = sprintf(
            '<g transform="translate(%d,%d) rotate(%s 8.5 14.5) translate(8.5,14.5) scale(%s) translate(-8.5,-14.5)">',
            $cx, $cy, $a, $sc
        );
        foreach ($map[$ch] as $s) {
            [$sx, $sy, $sw, $sh] = $seg[$s];
            $out[] = sprintf('<rect x="%d" y="%d" width="%d" height="%d" rx="1" fill="%s"/>',
                $sx, $sy, $sw, $sh, $color);
        }
        $out[] = '</g>';
    }
    $out[] = '</g>';

    // 背景色粗线横穿，把笔画切出缺口（cutout）。放在倾斜组外面，所以缺口是水平的，
    // 不会跟着字符一起转。宽度压到 2，再宽就影响人眼辨认了。
    $cy1 = random_int(10, $h - 10);
    $out[] = sprintf('<line x1="%d" y1="%d" x2="%d" y2="%d" stroke="#1a212c" stroke-width="2"/>',
        random_int(-6, 10), $cy1, random_int($w - 12, $w + 6), $cy1 + random_int(-10, 10));
    $out[] = '</svg>';

    echo implode('', $out);
}

function require_login(): void
{
    if (empty($_SESSION['user'])) {
        http_response_code(401);
        header('Content-Type: application/json; charset=utf-8');
        echo json_encode(['error' => '未登录'], JSON_UNESCAPED_UNICODE);
        exit;
    }
}

function csrf_token(): string
{
    if (empty($_SESSION['csrf'])) {
        $_SESSION['csrf'] = bin2hex(random_bytes(16));
    }
    return $_SESSION['csrf'];
}

function check_csrf(): void
{
    $token = $_SERVER['HTTP_X_CSRF'] ?? ($_POST['csrf'] ?? '');
    if (!is_string($token) || $token === '' || !hash_equals(csrf_token(), $token)) {
        http_response_code(419);
        header('Content-Type: application/json; charset=utf-8');
        echo json_encode(['error' => 'CSRF 校验失败，请刷新页面'], JSON_UNESCAPED_UNICODE);
        exit;
    }
}
