<?php
/**
 * ntpsrv 面板与门控共用的库
 * 数据全部落在 /data（挂载卷），容器重造不丢。
 */

const NTPSRV_DB      = '/data/ntpsrv.db';
const NTPSRV_CONF    = '/data/chrony.conf';
const NTPSRV_SRCDIR  = '/data/sources.d';
const NTPSRV_STATE   = '/data/state.json';
const NTPSRV_CHRONYC = '/usr/bin/chronyc';
const NTPSRV_PORT    = 10123;      // chronyd 只在这个端口上对容器内部服务
const NTPSRV_AUTH    = '/data/auth.json';
const NTPSRV_FAILS   = '/data/login_fails.json';
const NTPSRV_IPMAP   = '/data/ipmap.json';
const NTPSRV_OFFSET  = '/data/manual_offset.json';

/* ===================== 授时策略与手动校时 =====================
 * 策略 strict     ：上游失联即停服（默认，硬要求）
 * 策略 standalone ：上游失联也照常授时，对外 stratum 10（纯内网）
 * 手动校时只改"对外授出去的时间"（gate 重写应答包的 T2/T3），
 * 不改宿主时钟——容器没有 CAP_SYS_TIME，也刻意不去要。
 */
const MANUAL_MAX_ABS = 86400.0;      // ｜Δ｜ 上限 24 小时，再大该去改宿主时钟

function gate_policy(): string
{
    $p = setting('gate_policy', '');
    if ($p !== 'strict' && $p !== 'standalone') {
        $p = (getenv('GATE_POLICY') === 'standalone') ? 'standalone' : 'strict';
    }
    return $p;
}

function manual_holdoff(): float
{
    $v = (float) setting('manual_holdoff', '');
    if ($v <= 0) {
        $v = (float) (getenv('MANUAL_HOLDOFF_SEC') ?: 2);
    }
    return ($v >= 0 && $v <= 60) ? $v : 2.0;
}

function mono_now(): float
{
    $u = @file_get_contents('/proc/uptime');
    if ($u === false) {
        return microtime(true);
    }
    return (float) explode(' ', trim($u))[0];
}

function manual_offset(): array
{
    $raw = @file_get_contents(NTPSRV_OFFSET);
    $d = $raw ? json_decode($raw, true) : null;
    if (!is_array($d)) {
        return ['delta' => 0.0, 'pin' => false, 'set_at' => 0, 'set_by' => '',
                'host_at_set' => 0.0, 'mono_at_set' => 0.0];
    }
    return [
        'delta'       => (float) ($d['delta'] ?? 0),
        'pin'         => !empty($d['pin']),
        'set_at'      => (int) ($d['set_at'] ?? 0),
        'set_by'      => (string) ($d['set_by'] ?? ''),
        'host_at_set' => (float) ($d['host_at_set'] ?? 0),
        'mono_at_set' => (float) ($d['mono_at_set'] ?? 0),
    ];
}

function manual_offset_save(array $d): void
{
    @file_put_contents(NTPSRV_OFFSET, json_encode($d, JSON_UNESCAPED_UNICODE | JSON_PRESERVE_ZERO_FRACTION), LOCK_EX);
    @chmod(NTPSRV_OFFSET, 0600);
}

function manual_clear(string $who = ''): void
{
    $old = manual_offset();
    if (abs($old['delta']) < 0.0005) {
        return;
    }
    manual_offset_save(['delta' => 0.0, 'pin' => false, 'set_at' => time(), 'set_by' => $who,
                        'host_at_set' => microtime(true), 'mono_at_set' => mono_now()]);
    error_log(sprintf('[manual] cleared (old %+.1fs) by %s', $old['delta'], $who === '' ? 'system' : $who));
}

/** 宿主时钟是否被人从外部改过（Δ 的基准会因此失效） */
function host_jump(): bool
{
    $o = manual_offset();
    if (abs($o['delta']) < 0.0005 || $o['mono_at_set'] <= 0) {
        return false;
    }
    $expected = $o['host_at_set'] + (mono_now() - $o['mono_at_set']);
    return abs(microtime(true) - $expected) > 300;
}

/**
 * Δ 是否正在生效。
 *   pin=true  → 只要策略是 standalone 就生效（不理上游）
 *   pin=false → 仅当"确实没跟上游对齐"时生效，上游恢复即让位；
 *               但让位只在 |Δ| <= holdoff 时静默发生，否则不动 Δ（由人来决定），
 *               因为一次 3 分钟的时间回退比 3 分钟的恒定偏差更伤客户端。
 */
function offset_state(): array
{
    $o      = manual_offset();
    $delta  = $o['delta'];
    $policy = gate_policy();
    $gate   = gate_state();
    $synced = (bool) ($gate['open'] ?? false);

    $res = ['delta' => $delta, 'pin' => $o['pin'], 'policy' => $policy,
            'effective' => false, 'state' => 'none', 'synced' => $synced,
            'set_at' => $o['set_at'], 'set_by' => $o['set_by'],
            'holdoff' => manual_holdoff(), 'host_jump' => false];

    if ($policy !== 'standalone') {
        $res['state'] = abs($delta) < 0.0005 ? 'none' : 'ignored';
        return $res;
    }
    if (abs($delta) < 0.0005) {
        $res['state'] = 'none';
        return $res;
    }
    $res['host_jump'] = host_jump();
    if ($o['pin']) {
        $res['effective'] = true;
        $res['state']     = 'pinned';
        return $res;
    }
    if (!$synced) {
        $res['effective'] = true;
        $res['state']     = 'active';
        return $res;
    }
    // 上游可用：偏差无害就静默让位，有害则保持不动、等人工决定
    if (abs($delta) <= manual_holdoff()) {
        $res['state'] = 'yielded';
    } else {
        $res['effective'] = true;
        $res['state']     = 'conflict';
    }
    return $res;
}

function db(): PDO
{
    static $pdo = null;
    if ($pdo instanceof PDO) {
        return $pdo;
    }
    $dir = dirname(NTPSRV_DB);
    if (!is_dir($dir)) {
        @mkdir($dir, 0755, true);
    }
    $fresh = !file_exists(NTPSRV_DB);
    $pdo = new PDO('sqlite:' . NTPSRV_DB);
    $pdo->setAttribute(PDO::ATTR_ERRMODE, PDO::ERRMODE_EXCEPTION);
    $pdo->setAttribute(PDO::ATTR_DEFAULT_FETCH_MODE, PDO::FETCH_ASSOC);
    $pdo->exec('PRAGMA journal_mode=WAL');
    if ($fresh) {
        init_db($pdo);
    }
    return $pdo;
}

function init_db(PDO $pdo): void
{
    $pdo->exec('CREATE TABLE upstream (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        addr TEXT NOT NULL,
        port INTEGER NOT NULL DEFAULT 123,
        prefer INTEGER NOT NULL DEFAULT 0,
        enabled INTEGER NOT NULL DEFAULT 1,
        note TEXT NOT NULL DEFAULT "",
        created INTEGER NOT NULL DEFAULT 0
    )');

    $pdo->exec('CREATE TABLE setting (key TEXT PRIMARY KEY, value TEXT)');

    // 默认上游：国家授时中心优先，其次阿里云，pool 兜底。
    // 顺序只是默认排序，不等于强制优先（prefer 默认关闭，让 chrony 按质量选）。
    $seed = [
        ['ntp.ntsc.ac.cn',  123, 0, 1, '国家授时中心'],
        ['ntp.aliyun.com',  123, 0, 1, '阿里云'],
        ['ntp1.aliyun.com', 123, 0, 1, '阿里云 备用'],
        ['cn.pool.ntp.org', 123, 0, 1, 'pool 兜底'],
    ];
    $st = $pdo->prepare('INSERT INTO upstream (addr, port, prefer, enabled, note, created) VALUES (?,?,?,?,?,?)');
    foreach ($seed as $s) {
        $st->execute([$s[0], $s[1], $s[2], $s[3], $s[4], time()]);
    }

    $set = [
        'allow'        => '192.168.0.0/16,10.0.0.0/8,172.16.0.0/12',
        'gate_max_age' => '48',
        'failover_age' => '36',
    ];
    $sp = $pdo->prepare('INSERT INTO setting (key, value) VALUES (?,?)');
    foreach ($set as $k => $v) {
        $sp->execute([$k, $v]);
    }
}

function setting(string $key, string $default = ''): string
{
    $st = db()->prepare('SELECT value FROM setting WHERE key = ?');
    $st->execute([$key]);
    $v = $st->fetchColumn();
    return ($v === false || $v === null) ? $default : (string) $v;
}

function set_setting(string $key, string $value): void
{
    $st = db()->prepare('INSERT INTO setting (key, value) VALUES (?,?)
                         ON CONFLICT(key) DO UPDATE SET value = excluded.value');
    $st->execute([$key, $value]);
}

function upstreams(): array
{
    return db()->query('SELECT * FROM upstream ORDER BY enabled DESC, prefer DESC, id ASC')->fetchAll();
}

/** 把库里的配置渲染成 chrony.conf + sources.d/upstream.sources */
function render_config(): void
{
    if (!is_dir(NTPSRV_SRCDIR)) {
        @mkdir(NTPSRV_SRCDIR, 0755, true);
    }
    if (!is_dir('/data/log/chrony')) {
        @mkdir('/data/log/chrony', 0755, true);
    }

    $allow = [];
    foreach (explode(',', setting('allow')) as $cidr) {
        $cidr = trim($cidr);
        if ($cidr !== '' && preg_match('#^[0-9a-fA-F:.]+(/\d{1,3})?$#', $cidr)) {
            $allow[] = $cidr;
        }
    }
    $allow[] = '127.0.0.1';   // 门控与 chronyc 自查用

    $lines = [
        '# 由 ntpsrv 面板生成，勿手改：改配置请走 http://<host>:<port>/',
        '# 生成时间 ' . date('c'),
        '',
        '# 只对容器内部服务，对外由 gate.php 在 123 上把门',
        'port ' . NTPSRV_PORT,
        'bindaddress 127.0.0.1',
        'cmdport 0',
        '',
        'driftfile /data/chrony.drift',
        'logdir /data/log/chrony',
        'sourcedir ' . NTPSRV_SRCDIR,
        '',
        '# 允许来问的地址（面板里的白名单）',
    ];
    foreach (array_unique($allow) as $a) {
        $lines[] = 'allow ' . $a;
    }
    $lines[] = '';
    file_put_contents(NTPSRV_CONF, implode("\n", $lines) . "\n");

    $src = ['# 上游列表由面板生成：server + iburst + 16 秒轮询，切换更快',
            '# 注意：chrony 的配置行不支持行内注释（server ... # 备注 会让整行被丢弃），备注一律单独成行', ''];
    foreach (upstreams() as $u) {
        if (!(int) $u['enabled']) {
            continue;
        }
        if ($u['note'] !== '') {
            $src[] = '# ' . $u['note'];
        }
        $opt = ' iburst minpoll 4 maxpoll 4';
        if ((int) $u['prefer']) {
            $opt .= ' prefer';
        }
        if ((int) $u['port'] !== 123) {
            $opt .= ' port ' . (int) $u['port'];
        }
        $src[] = 'server ' . $u['addr'] . $opt;
    }
    file_put_contents(NTPSRV_SRCDIR . '/upstream.sources', implode("\n", $src) . "\n");
}

function chronyc(string $args): string
{
    $out = @shell_exec(NTPSRV_CHRONYC . ' ' . $args . ' 2>&1');
    return $out === null ? '' : trim($out);
}

function tracking(): array
{
    $r = [];
    foreach (explode("\n", chronyc('-n tracking')) as $line) {
        $p = strpos($line, ':');
        if ($p === false) {
            continue;
        }
        $r[trim(substr($line, 0, $p))] = trim(substr($line, $p + 1));
    }
    return $r;
}

/** chronyc -n sources 解析成结构化数组 */
function sources(): array
{
    $rows = [];
    foreach (explode("\n", chronyc('-n sources')) as $line) {
        if (!preg_match('/^([\^=])([*+\-x~?])\s+(\S+)\s+(\d+)\s+(\d+)\s+([0-7]+)\s+(\S+)\s*(.*)$/', $line, $m)) {
            continue;
        }
        $lastrx = $m[7];
        $age    = null;
        if (preg_match('/^(\d+)([smhd])?$/', $lastrx, $a)) {
            $age = (int) $a[1];
            switch ($a[2] ?? '') {
                case 'm': $age *= 60; break;
                case 'h': $age *= 3600; break;
                case 'd': $age *= 86400; break;
            }
        }
        $rows[] = [
            'selected' => ($m[1] === '^' && $m[2] === '*'),
            'state'    => $m[2],
            'addr'     => $m[3],
            'stratum'  => (int) $m[4],
            'poll'     => (int) $m[5],
            'reach'    => $m[6],
            'lastrx'   => $lastrx,
            'age'      => $age,
            'detail'   => trim($m[8]),
        ];
    }
    return $rows;
}

function gate_state(): array
{
    $raw = @file_get_contents(NTPSRV_STATE);
    if ($raw === false) {
        return ['open' => false, 'reason' => '门控尚未报告状态', 'ts' => 0];
    }
    $s = json_decode($raw, true);
    return is_array($s) ? $s : ['open' => false, 'reason' => '状态文件损坏', 'ts' => 0];
}

function build_info(): array
{
    $raw = @file_get_contents('/etc/ntpsrv-build.json');
    $d = $raw ? json_decode($raw, true) : null;
    return is_array($d) ? $d : ['version' => 'unknown', 'commit' => 'unknown', 'build_time' => 'unknown'];
}

function disk_free_mb(string $path = '/data'): int
{
    $f = @disk_free_space($path);
    return $f === false ? -1 : (int) round($f / 1048576);
}

/**
 * 直连探测任意候选上游（不经 chronyd），用于"这个地址能不能用"的判断。
 * 返回 offset（秒，正数表示服务器比本机快）与 rtt。
 */
function ntp_probe(string $host, int $port = 123, float $timeout = 2.0): array
{
    $host = trim($host);
    if ($host === '') {
        return ['ok' => false, 'error' => '地址为空'];
    }
    $ip = filter_var($host, FILTER_VALIDATE_IP) ? $host : @gethostbyname($host);
    if (!filter_var($ip, FILTER_VALIDATE_IP)) {
        return ['ok' => false, 'error' => 'DNS 解析失败'];
    }
    $sock = @stream_socket_client("udp://{$ip}:{$port}", $errno, $errstr, $timeout);
    if (!$sock) {
        return ['ok' => false, 'error' => "无法建立 UDP 连接: {$errstr}"];
    }
    stream_set_timeout($sock, (int) $timeout + 1);
    $t1 = microtime(true);
    fwrite($sock, "\x23" . str_repeat("\x00", 47));   // VN=4, mode=3(client)
    $resp = fread($sock, 512);
    $t4 = microtime(true);
    fclose($sock);

    if ($resp === false || strlen($resp) < 48) {
        return ['ok' => false, 'error' => '无应答（超时或被丢包）', 'ip' => $ip];
    }
    $li      = (ord($resp[0]) >> 6) & 3;
    $mode    = ord($resp[0]) & 7;
    $stratum = ord($resp[1]);
    $refid   = substr($resp, 12, 4);
    $refid   = ctype_print($refid) ? $refid : (ord($refid[0]) . '.' . ord($refid[1]) . '.' . ord($refid[2]) . '.' . ord($refid[3]));

    // 时间戳走 4 个 16 位字：armv7 的 32 位 PHP 上 unpack('N') 会溢出（见 gate.php 同一段注释）
    $w  = unpack('n4', substr($resp, 40, 8));
    $t3 = ($w[1] * 65536.0 + $w[2]) + ($w[3] * 65536.0 + $w[4]) / 4294967296.0 - 2208988800.0;
    $offset = $t3 - ($t1 + $t4) / 2;    // 用本地到达/离开时刻近似，足够判断可用性

    return [
        'ok'      => ($stratum >= 1 && $stratum <= 15 && $mode === 4),
        'ip'      => $ip,
        'stratum' => $stratum,
        'leap'    => $li,
        'refid'   => $refid,
        'rtt_ms'  => round(($t4 - $t1) * 1000, 1),
        'offset_ms' => round($offset * 1000, 1),
        'server_time' => gmdate('Y-m-d H:i:s', (int) $t3) . ' UTC',
    ];
}

/** 把策略落到 chrony 运行时：standalone 时允许"未同步也应答"（对外 stratum 10） */
function apply_policy(): string
{
    if (gate_policy() === 'standalone') {
        $r = chronyc('local stratum 10');
        return 'standalone: ' . ($r === '' ? '已开启本地授时(stratum 10)' : $r);
    }
    // strict 下必须关掉 local，否则门控万一挂掉会有窗口发 stratum 10
    $r = chronyc('local off');
    manual_clear('policy=strict');
    return 'strict: ' . ($r === '' ? '已关闭本地授时' : $r);
}

/** 上游配置变更：热加载 sources；ACL/端口这类变更要重启 chronyd（由看门狗拉起） */
function apply_config(bool $restart): string
{
    render_config();
    ipmap_refresh(true);
    if ($restart) {
        @shell_exec('pkill -f "chronyd -x" 2>/dev/null');
        return '已保存，chronyd 正在重启（约 5–20 秒恢复同步，期间门控保持关闭）';
    }
    $r = chronyc('reload sources');
    return trim($r) === '' ? '已保存并热加载（200 OK）' : '已保存并热加载：' . trim($r);
}

/* ======================= 域名 → IP 映射 =======================
 * chronyc -n sources 只给 IP，配置里写的是域名。不做这层映射，
 * 面板永远显示"待生效"，gate.php 的上游看护对域名源直接不生效。
 */
function resolve_ips(string $addr): array
{
    $addr = trim($addr);
    if ($addr === '') {
        return [];
    }
    if (filter_var($addr, FILTER_VALIDATE_IP)) {
        return [$addr];
    }
    $out = [];
    $recs = @dns_get_record($addr, DNS_A);
    if (is_array($recs)) {
        foreach ($recs as $r) {
            if (!empty($r['ip'])) {
                $out[] = $r['ip'];
            }
        }
    }
    if (!$out) {
        $ip = @gethostbyname($addr);
        if (filter_var($ip, FILTER_VALIDATE_IP)) {
            $out[] = $ip;
        }
    }
    return array_values(array_unique($out));
}

/** 返回 addr => [ip,...]；带磁盘缓存，默认 300 秒内不重复解析（DNS 卡住也不拖垮页面） */
function ipmap_refresh(bool $force = false): array
{
    $cur = [];
    $raw = @file_get_contents(NTPSRV_IPMAP);
    if ($raw) {
        $j = json_decode($raw, true);
        if (is_array($j) && isset($j['map']) && is_array($j['map'])) {
            $cur = $j;
        }
    }
    if (!$force && isset($cur['_ts']) && (time() - (int) $cur['_ts']) < 300 && !empty($cur['map'])) {
        return $cur['map'];
    }
    $map = [];
    foreach (upstreams() as $u) {
        if (!(int) $u['enabled']) {
            continue;
        }
        $map[$u['addr']] = resolve_ips($u['addr']);
    }
    @file_put_contents(NTPSRV_IPMAP, json_encode(['_ts' => time(), 'map' => $map], JSON_UNESCAPED_SLASHES), LOCK_EX);
    return $map;
}

function ip_owner(array $map): array
{
    $o = [];
    foreach ($map as $addr => $ips) {
        foreach ((array) $ips as $ip) {
            $o[$ip] = $addr;
        }
    }
    return $o;
}

/* ============================ 认证 ============================
 * 面板不再用 nginx basic auth（那样做不了"首次免密设置"），
 * 改成 /data/auth.json + PHP session：
 *   - 首次启动 5 分钟内可免密设密码（SETUP_WINDOW 可调），超时必须用恢复码
 *   - 恢复码每次容器启动重新生成，只存最新一把，打印在 docker logs
 *   - 密码只存 bcrypt hash；恢复码是独立凭证，不是密码的任何变换
 */
function setup_window(): int
{
    $v = (int) getenv('SETUP_WINDOW');
    return ($v >= 60 && $v <= 86400) ? $v : 300;
}

function auth_load(): array
{
    $raw = @file_get_contents(NTPSRV_AUTH);
    $d = $raw ? json_decode($raw, true) : null;
    if (!is_array($d)) {
        $d = [
            'hash'           => '',
            'recovery'       => '',
            'created'        => time(),
            'setup_deadline' => time() + setup_window(),
            'updated'        => time(),
        ];
        auth_save($d);
        return $d;
    }
    foreach (['hash' => '', 'recovery' => '', 'created' => 0, 'setup_deadline' => 0, 'updated' => 0] as $k => $v) {
        if (!array_key_exists($k, $d)) {
            $d[$k] = $v;
        }
    }
    return $d;
}

function auth_save(array $d): void
{
    $d['updated'] = time();
    @file_put_contents(NTPSRV_AUTH, json_encode($d, JSON_PRETTY_PRINT | JSON_UNESCAPED_UNICODE), LOCK_EX);
    @chmod(NTPSRV_AUTH, 0600);
}

function auth_has_password(): bool
{
    $a = auth_load();
    return ($a['hash'] ?? '') !== '';
}

const RECOVERY_ABC = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789';   // 去掉 0/O/1/I，避免手输歧义

/** 16 位 base32 = 80 bit，形如 NTPR-K7QD-3MFX-92RA-8TVB */
function recovery_new(): string
{
    $s = '';
    for ($i = 0; $i < 16; $i++) {
        $s .= RECOVERY_ABC[random_int(0, 31)];
    }
    return 'NTPR-' . implode('-', str_split($s, 4));
}

function recovery_normalize(string $s): string
{
    $s = strtoupper(preg_replace('/[^A-Za-z0-9]/', '', $s));
    if (strpos($s, 'NTPR') === 0) {
        $s = substr($s, 4);
    }
    return $s;
}

function auth_verify_recovery(string $input): bool
{
    $a   = auth_load();
    $cur = recovery_normalize((string) ($a['recovery'] ?? ''));
    $in  = recovery_normalize($input);
    return $cur !== '' && $in !== '' && hash_equals($cur, $in);
}

/** 返回 ['ok'=>bool,'via'=>'password'|'recovery'|''] */
function auth_verify(string $input): array
{
    if ($input === '') {
        return ['ok' => false, 'via' => ''];
    }
    $a = auth_load();
    if (($a['hash'] ?? '') !== '' && password_verify($input, $a['hash'])) {
        return ['ok' => true, 'via' => 'password'];
    }
    if (auth_verify_recovery($input)) {
        return ['ok' => true, 'via' => 'recovery'];
    }
    return ['ok' => false, 'via' => ''];
}

function boot_session(): void
{
    if (session_status() === PHP_SESSION_ACTIVE) {
        return;
    }
    $dir = '/data/session';
    if (!is_dir($dir)) {
        @mkdir($dir, 0700, true);
    }
    @session_save_path($dir);
    session_name('ntpsrv_sid');
    session_set_cookie_params([
        'lifetime' => 7 * 86400,
        'path'     => '/',
        'httponly' => true,
        'samesite' => 'Lax',
    ]);
    @session_start();
}

function logged_in(): bool
{
    return !empty($_SESSION['login_at']);
}

function current_ip(): string
{
    return $_SERVER['REMOTE_ADDR'] ?? '0.0.0.0';
}

/* 登录限速：同 IP 5 次失败锁 5 分钟 */
function fails_load(): array
{
    $raw = @file_get_contents(NTPSRV_FAILS);
    $d = $raw ? json_decode($raw, true) : null;
    return is_array($d) ? $d : [];
}

function fails_save(array $d): void
{
    @file_put_contents(NTPSRV_FAILS, json_encode($d, JSON_UNESCAPED_SLASHES), LOCK_EX);
}

function rl_check(): array
{
    $d  = fails_load();
    $ip = current_ip();
    $e  = $d[$ip] ?? null;
    if (!is_array($e)) {
        return ['blocked' => false, 'left' => 5, 'wait' => 0];
    }
    if (($e['until'] ?? 0) > time()) {
        return ['blocked' => true, 'left' => 0, 'wait' => (int) $e['until'] - time()];
    }
    return ['blocked' => false, 'left' => max(0, 5 - (int) ($e['n'] ?? 0)), 'wait' => 0];
}

function rl_note(bool $ok): void
{
    $d  = fails_load();
    $ip = current_ip();
    if ($ok) {
        unset($d[$ip]);
        fails_save($d);
        return;
    }
    $e = $d[$ip] ?? ['n' => 0, 'first' => time(), 'until' => 0];
    if (time() - (int) $e['first'] > 300) {      // 窗口过了重新计数
        $e = ['n' => 0, 'first' => time(), 'until' => 0];
    }
    $e['n'] = (int) $e['n'] + 1;
    if ($e['n'] >= 5) {
        $e['until'] = time() + 300;
        $e['n']     = 0;
        $e['first'] = time();
    }
    $d[$ip] = $e;
    fails_save($d);
}

function csrf_token(): string
{
    if (empty($_SESSION['csrf'])) {
        $_SESSION['csrf'] = bin2hex(random_bytes(16));
    }
    return $_SESSION['csrf'];
}

function csrf_ok(): bool
{
    $t = $_POST['csrf'] ?? '';
    return is_string($t) && $t !== '' && hash_equals(csrf_token(), $t);
}

/** 访问控制：没设密码 → setup；没登录 → login。页面开头调用 */
function require_login(): void
{
    boot_session();
    if (!auth_has_password()) {
        header('Location: setup.php');
        exit;
    }
    if (!logged_in()) {
        header('Location: login.php');
        exit;
    }
}

/** 页面里的实际时区名与偏移，给大屏用。
 *  php-fpm 若没把 TZ 传进 pool（clear_env），退回读 /etc/localtime 链接，别再退回 UTC。 */
function tz_info(): array
{
    $name = getenv('TZ');
    if ($name === false || $name === '') {
        $lk = @readlink('/etc/localtime');
        if (is_string($lk) && ($p = strpos($lk, 'zoneinfo/')) !== false) {
            $name = substr($lk, $p + 9);
        }
    }
    if (!is_string($name) || $name === '') {
        $name = date_default_timezone_get();
    }
    try {
        $off = (new DateTime('now', new DateTimeZone($name)))->getOffset();
    } catch (Throwable $e) {
        $name = 'UTC';
        $off  = 0;
    }
    return ['name' => $name, 'offset' => $off];
}

function json_out($data, int $code = 200): void
{
    http_response_code($code);
    header('Content-Type: application/json; charset=utf-8');
    header('Cache-Control: no-store');
    echo json_encode($data, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
    exit;
}
