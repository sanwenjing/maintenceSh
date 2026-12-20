<?php
/**
 * NTP 门控 + 上游看护
 *
 * 监听 0.0.0.0:123，只在「上游样本仍然新鲜」时把请求转给 chronyd(127.0.0.1:10123)。
 *
 * 为什么不直接让 chronyd 对外：
 *   实测 chrony 4.8 在上游全部消失后仍以 Normal / stratum 3 应答（`chronyc offline` 之后
 *   150 秒仍在应答），只是自己"未同步"时回 LI=3 + stratum=0 的软信号。我们要的是
 *   "拿不到上游更新就不给时间"，所以门由我们自己把，判据用最直接的信号：
 *   chronyc sources 里被选中源那一行的 LastRx（距上一条有效样本多少秒）。
 *
 * 为什么还要看护上游：
 *   chrony 判"源失效"要等 reach 寄存器归零，也就是连续 8 次没回应（minpoll 4 → 16 秒一次）
 *   ≈128 秒。实测：主源停掉后 120 秒它仍是 ^*，备源早已 reach=377 却不被采用；门控在 48 秒
 *   就关门了，中间 80 秒对外是断的。所以加一层：某个源自己的样本年龄超过 FAILOVER_AGE 就把
 *   它运行时摘掉（chronyc delete），让 chrony 立刻改选其它源；隔离期满再加回来
 *   （chronyc add server ...）。两条命令都不动配置文件，也不重置其它源的统计。
 */

const LISTEN   = 'udp://0.0.0.0:123';
const UPSTREAM = 'udp://127.0.0.1:10123';
// 状态文件写内存盘 /dev/shm（每 5 秒一次；写 /data 会磨 eMMC/SD 卡）。重启即丢，5 秒内由 gate 重建，
// 不持久化也就不用担心重启后读到"上一世的旧状态"。
const STATE    = '/dev/shm/ntpsrv/state.json';
const CHRONYC  = '/usr/bin/chronyc';
const DB       = '/data/ntpsrv.db';

const QUARANTINE_SEC = 150;   // 摘掉的源隔离多久后再尝试加回

$envAge  = (int) (getenv('GATE_MAX_AGE') ?: 48);
$envFail = (int) (getenv('FAILOVER_AGE') ?: 36);
$mode    = getenv('GATE_MODE') ?: 'drop';   // drop = 不回包；deny = 回 LI=3/stratum=0 的拒绝包
$every   = 5;                                // 状态刷新 / 看护间隔（秒），也是拒服的判定粒度

function logline(string $msg): void
{
    echo date('c') . ' ' . $msg . PHP_EOL;
}

function db(): ?PDO
{
    static $pdo = null;
    if ($pdo instanceof PDO) {
        return $pdo;
    }
    try {
        $pdo = new PDO('sqlite:' . DB);
        $pdo->setAttribute(PDO::ATTR_ERRMODE, PDO::ERRMODE_EXCEPTION);
        $pdo->setAttribute(PDO::ATTR_DEFAULT_FETCH_MODE, PDO::FETCH_ASSOC);
    } catch (Throwable $e) {
        return null;
    }
    return $pdo;
}

function db_setting(string $key, int $fallback): int
{
    $pdo = db();
    if (!$pdo) {
        return $fallback;
    }
    try {
        $st = $pdo->prepare('SELECT value FROM setting WHERE key = ?');
        $st->execute([$key]);
        $v = $st->fetchColumn();
        return ($v !== false && (int) $v >= 8) ? (int) $v : $fallback;
    } catch (Throwable $e) {
        return $fallback;
    }
}

/** 启用的上游列表：addr => 行 */
function db_str(string $key, string $fallback = ''): string
{
    $pdo = db();
    if (!$pdo) {
        return $fallback;
    }
    try {
        $st = $pdo->prepare('SELECT value FROM setting WHERE key = ?');
        $st->execute([$key]);
        $v = $st->fetchColumn();
        return ($v === false || $v === null) ? $fallback : (string) $v;
    } catch (Throwable $e) {
        return $fallback;
    }
}

function upstream_list(): array
{
    $pdo = db();
    if (!$pdo) {
        return [];
    }
    try {
        $rows = $pdo->query('SELECT addr, port FROM upstream WHERE enabled = 1 ORDER BY id')->fetchAll();
    } catch (Throwable $e) {
        return [];
    }
    $out = [];
    foreach ($rows as $r) {
        $out[$r['addr']] = $r;
    }
    return $out;
}

/**
 * chronyc -n sources 只给 IP，而配置里写的是域名（ntp.aliyun.com 这种）。
 * 不做这层映射，看护逻辑对域名源完全不生效 —— 那就退化成 chrony 自己
 * 等 reach 归零的 ~128 秒，接管能力等于没有。
 *
 * 注意：这里**只读文件，不做 DNS**。纯内网里 dns_get_record 会阻塞好几秒，
 * 而这段代码在门控主循环里 —— 阻塞一次就是几秒不回应答。解析由面板侧
 * （lib.php ipmap_refresh）在页面请求/启动时做，带 300 秒缓存。
 */
function read_ipmap(): array
{
    $raw = @file_get_contents('/data/ipmap.json');
    $j   = $raw ? json_decode($raw, true) : null;
    return (is_array($j) && isset($j['map']) && is_array($j['map'])) ? $j['map'] : [];
}

function read_text(string $path): string
{
    $s = @file_get_contents($path);
    return $s === false ? '' : trim($s);
}

/** 当前是否要"改授时值"：策略 standalone、有 Δ、且按规则生效 */
function current_delta(string $policy, array $gate, float $hold): float
{
    if ($policy !== 'standalone') {
        return 0.0;
    }
    $raw = @file_get_contents('/data/manual_offset.json');
    $o   = $raw ? json_decode($raw, true) : null;
    if (!is_array($o)) {
        return 0.0;
    }
    $delta = (float) ($o['delta'] ?? 0);
    if (abs($delta) < 0.0005) {
        return 0.0;
    }
    if (!empty($o['pin'])) {                 // 强制生效：不理上游
        return $delta;
    }
    if (empty($gate['open'])) {              // 没对齐 → 手动值生效
        return $delta;
    }
    // 上游可用：偏差无害就让位，有害保持（与 lib.php offset_state() 的规则一致）
    return (abs($delta) <= $hold) ? 0.0 : $delta;
}

/**
 * 把应答包里"服务器时间"整体加上 Δ 秒。
 * NTP 48 字节布局：0 头 / 1 stratum / 2 poll / 3 precision / 4-7 root delay /
 * 8-11 root disp / 12-15 refid / 16-23 reference / 24-31 originate(T1) /
 * 32-39 receive(T2) / 40-47 transmit(T3)。
 * 只动能代表"服务器时间"的 T2、T3——**绝不能碰 originate**：
 * 客户端会核对 originate 是否等于自己发出的 T1，改了就直接判这条应答无效。
 */
function shift_packet(string $p, float $delta): string
{
    foreach ([32, 40] as $off) {
        $p = substr_replace($p, shift_ts(substr($p, $off, 8), $delta), $off, 8);
    }
    return $p;
}

function shift_ts(string $ts8, float $delta): string
{
    [$shi, $slo, $fhi, $flo] = ts_words($ts8);
    $sec  = $shi * 65536.0 + $slo;          // 浮点：3.9e9 量级，别用整数
    $frac = $fhi * 65536.0 + $flo;
    $dsec  = floor($delta);
    $dfrac = ($delta - $dsec) * 4294967296.0;
    return ts_pack($sec + $dsec, $frac + $dfrac);
}

function upstream_keys(): array
{
    $pdo = db();
    if (!$pdo) {
        return [];
    }
    try {
        return $pdo->query('SELECT addr FROM upstream WHERE enabled = 1 ORDER BY id')->fetchAll(PDO::FETCH_COLUMN);
    } catch (Throwable $e) {
        return [];
    }
}

function resolve_ips(string $addr): array
{
    $addr = trim($addr);
    if ($addr === '') {
        return [];
    }
    if (filter_var($addr, FILTER_VALIDATE_IP)) {
        return [$addr];
    }
    $out  = [];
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

/** 一个上游（可能是域名，对应多个 IP）当前在 chronyc 里的那条记录；优先取最新的 */
function src_of(string $addr, array $ipmap, array $srcs): ?array
{
    $ips = $ipmap[$addr] ?? (filter_var($addr, FILTER_VALIDATE_IP) ? [$addr] : []);
    $best = null;
    foreach ($ips as $ip) {
        if (!isset($srcs[$ip])) {
            continue;
        }
        $s = $srcs[$ip];
        if ($best === null || ($s['age'] !== null && ($best['age'] === null || $s['age'] < $best['age']))) {
            $best = $s;
            $best['ip'] = $ip;
        }
    }
    return $best;
}

function parse_age(string $s): ?int
{
    if ($s === '' || $s === '-') {
        return null;
    }
    if (preg_match('/^(\d+)([smhd])?$/', $s, $m)) {
        $n = (int) $m[1];
        switch ($m[2] ?? '') {
            case 'm': $n *= 60; break;
            case 'h': $n *= 3600; break;
            case 'd': $n *= 86400; break;
        }
        return $n;
    }
    return null;
}

/** 解析 chronyc -n sources 全部行：addr => [state, stratum, reach, age] */
function read_sources(): array
{
    $raw = @shell_exec(CHRONYC . ' -n sources 2>&1') ?: '';
    $out = [];
    foreach (explode("\n", $raw) as $line) {
        if (!preg_match('/^([\^=])([*+\-x~?])\s+(\S+)\s+(\d+)\s+(\d+)\s+([0-7]+)\s+(\S+)/', $line, $m)) {
            continue;
        }
        $out[$m[3]] = [
            'state'   => $m[2],
            'stratum' => (int) $m[4],
            'reach'   => $m[6],
            'age'     => parse_age($m[7]),
        ];
    }
    return $out;
}

/**
 * 判据（四条全过才开门）：
 *   1. 存在被选中的系统源（state=*）
 *   2. stratum 在 1..15
 *   3. reach 非 0（源可达）
 *   4. LastRx <= 阈值（最近一条样本足够新鲜）
 */
function eval_gate(array $srcs, int $maxAge): array
{
    $selAddr = null;
    foreach ($srcs as $addr => $s) {
        if ($s['state'] === '*') {
            $selAddr = $addr;
            break;
        }
    }
    if ($selAddr === null) {
        return ['open' => false, 'reason' => '没有可用的系统源', 'source' => '',
                'stratum' => 0, 'reach' => '0', 'last_age' => null];
    }
    $s    = $srcs[$selAddr];
    $base = ['source' => $selAddr, 'stratum' => $s['stratum'], 'reach' => $s['reach'], 'last_age' => $s['age']];

    if ($s['stratum'] < 1 || $s['stratum'] > 15) {
        return ['open' => false, 'reason' => 'stratum 异常(' . $s['stratum'] . ')'] + $base;
    }
    if ($s['reach'] === '0' || $s['reach'] === '') {
        return ['open' => false, 'reason' => '上游不可达(reach=0)'] + $base;
    }
    if ($s['age'] === null) {
        return ['open' => false, 'reason' => '读不到样本年龄'] + $base;
    }
    if ($s['age'] > $maxAge) {
        return ['open' => false, 'reason' => '上游样本过旧(' . $s['age'] . 's > ' . $maxAge . 's)'] + $base;
    }
    return ['open' => true, 'reason' => 'ok'] + $base;
}

function chrony(string $args): string
{
    return trim((string) @shell_exec(CHRONYC . ' ' . $args . ' 2>&1'));
}

/**
 * NTP 时间戳（1900 年起的 64 位定点秒）在这台机器上怎么算，是这文件最容易踩空的地方：
 * 现在约 3.9×10⁹ 秒，已经越过 32 位有符号整数上限（2.1×10⁹）。armv7（玩客云）上的 PHP
 * 整数就是 32 位，(int) 转换与 unpack('N') 都会溢出，算出来的时间戳是错的。
 * 所以全程只用 < 2^16 的整数做拼装：时间戳拆成 4 个 16 位字，需要加减时才升成浮点。
 * 浮点在 3.9e9 量级仍有约 1 微秒分辨率，远超本项目的毫秒级需求。
 */

/** 8 字节时间戳 → [sec_hi, sec_lo, frac_hi, frac_lo]，每个都 < 2^16 */
function ts_words(string $ts8): array
{
    $w = unpack('n4', substr($ts8, 0, 8));
    return [(int) $w[1], (int) $w[2], (int) $w[3], (int) $w[4]];
}

/** [秒, 小数部分(0..2^32)] → 8 字节时间戳 */
function ts_pack(float $sec, float $frac): string
{
    while ($frac >= 4294967296.0) { $frac -= 4294967296.0; $sec += 1.0; }
    while ($frac < 0.0)           { $frac += 4294967296.0; $sec -= 1.0; }

    $shi = (int) floor($sec / 65536.0);
    $slo = (int) round($sec - $shi * 65536.0);
    if ($slo >= 65536) { $shi += 1; $slo -= 65536; }

    $fhi = (int) floor($frac / 65536.0);
    $flo = (int) round($frac - $fhi * 65536.0);
    if ($flo >= 65536) { $fhi += 1; $flo -= 65536; }
    if ($fhi >= 65536) {                                  // 小数进位到秒
        $fhi -= 65536; $slo += 1;
        if ($slo >= 65536) { $slo -= 65536; $shi += 1; }
    }

    return pack('n4', $shi & 0xFFFF, $slo & 0xFFFF, $fhi & 0xFFFF, $flo & 0xFFFF);
}

function ntp_ts(): string
{
    $t    = microtime(true) + 2208988800.0;
    $sec  = floor($t);
    $frac = ($t - $sec) * 4294967296.0;
    return ts_pack($sec, $frac);
}

/**
 * 独立授时模式下若当前没有任何可用上游，把应答的 stratum 改写成 10。
 * 原因：chrony 判定"失去同步"极慢（实测可达数分钟），期间它会继续按旧值
 * 报 stratum 3，等于对外宣称"我是三级可信"，而实际已是自由运行的本地时钟。
 * 改成 10 是如实告知客户端"这是低可信的本地时钟"，客户端据此降权/告警。
 */
function mark_local(string $p): string
{
    if (strlen($p) >= 48) {
        $p[1] = chr(10);
    }
    return $p;
}

/** 拒绝包：LI=3(未同步) + stratum 0 + refid "DENY"，客户端据此判定"不可用" */
function send_deny($srv, string $req, string $peer): void
{
    $now = ntp_ts();
    $pkt = "\xE4"
         . "\x00"
         . (isset($req[2]) ? $req[2] : "\x04")
         . "\x00"
         . pack('N2', 0, 0)
         . 'DENY'
         . str_repeat("\x00", 8)
         . (strlen($req) >= 48 ? substr($req, 40, 8) : str_repeat("\x00", 8))
         . $now
         . $now;
    @stream_socket_sendto($srv, $pkt, 0, $peer);
}

$ctx = stream_context_create(['socket' => ['so_reuseaddr' => true]]);
$srv = @stream_socket_server(LISTEN, $errno, $errstr, STREAM_SERVER_BIND, $ctx);
if (!$srv) {
    logline("bind 123 失败: {$errstr} ({$errno})");
    exit(1);
}
stream_set_blocking($srv, false);
if (!is_dir(dirname(STATE))) {
    @mkdir(dirname(STATE), 0755, true);
}

$up = @stream_socket_client(UPSTREAM, $e1, $e2, 1.0);

$open       = false;
$lastCheck  = 0.0;
$quarantine = [];                       // addr => 到期时间戳
$state      = ['open' => false, 'reason' => 'starting'];
$policy     = 'strict';
$hold       = 2.0;
$delta      = 0.0;                      // 实际加到应答包上的偏移（秒）
$deltaShown = 0.0;
$markLocal  = false;                    // 是否需要把 stratum 降级为 10

logline('gate up: listen=' . LISTEN . ' upstream=' . UPSTREAM . ' mode=' . $mode
    . ' policy=' . (db_str('gate_policy', getenv('GATE_POLICY') ?: 'strict')));

while (true) {
    $now = microtime(true);
    if ($now - $lastCheck >= $every) {
        $lastCheck   = $now;
        $maxAge      = db_setting('gate_max_age', $envAge);
        $failoverAge = db_setting('failover_age', $envFail);
        $policy      = db_str('gate_policy', getenv('GATE_POLICY') ?: 'strict');
        if ($policy !== 'standalone') {
            $policy = 'strict';
        }
        $hold = (float) db_str('manual_holdoff', (string) (getenv('MANUAL_HOLDOFF_SEC') ?: '2'));
        if ($hold < 0 || $hold > 60) {
            $hold = 2.0;
        }
        $srcs        = read_sources();
        $ups         = upstream_list();
        $ipmap       = read_ipmap();
        $owner       = [];
        foreach ($ipmap as $a => $ips) {
            foreach ((array) $ips as $ip) {
                $owner[$ip] = $a;
            }
        }

        // ---- 上游看护：单个源样本过旧就运行时摘掉，隔离期满再加回 ----
        foreach ($quarantine as $addr => $until) {
            if (!isset($ups[$addr])) {      // 面板里删掉了，别再折腾
                unset($quarantine[$addr]);
                continue;
            }
            if ($now >= $until) {
                $opt = 'port ' . (int) $ups[$addr]['port'] . ' iburst minpoll 4 maxpoll 4';
                $msg = chrony('add server ' . $addr . ' ' . $opt);
                logline('source ' . $addr . ' 隔离期满，重新加入: ' . $msg);
                unset($quarantine[$addr]);  // 无论成败都清掉，避免死循环
            }
        }
        if (count($ups) > 1) {              // 只剩一个源时摘掉没有意义，反而阻碍它自己恢复
            foreach ($ups as $addr => $r) {
                if (isset($quarantine[$addr])) {
                    continue;
                }
                $s = src_of($addr, $ipmap, $srcs);
                if ($s === null) {
                    continue;
                }
                $age = $s['age'];
                if ($age !== null && $age > $failoverAge) {
                    // chronyc delete 认的是地址，域名源要把它的每个 IP 都摘掉
                    $msg = '';
                    foreach (($ipmap[$addr] ?? [$s['ip']]) as $ip) {
                        $msg .= ' [del ' . $ip . ': ' . chrony('delete ' . $ip) . ']';
                    }
                    $quarantine[$addr] = $now + QUARANTINE_SEC;
                    logline('source ' . $addr . '(' . $s['ip'] . ') 样本 ' . $age . 's 无更新（> ' . $failoverAge
                        . 's），运行时摘除以促成接管: ' . $msg);
                }
            }
        }

        $state = eval_gate(read_sources(), $maxAge);   // 摘除后重新读一次，判定用最新事实
        $state['source_name']  = $owner[$state['source'] ?? ''] ?? '';
        $state['ts']           = time();
        $state['max_age']      = $maxAge;
        $state['failover_age'] = $failoverAge;
        $state['mode']         = $mode;
        $state['policy']       = $policy;
        $state['quarantined']  = [];
        foreach ($quarantine as $addr => $until) {
            $state['quarantined'][$addr] = max(0, (int) ($until - $now));
        }

        // 独立授时模式：不因为"没有新鲜上游"而关门，改用本地时钟继续授时。
        // 评估原因保留在 reason_eval 里，供面板显示"为什么现在是本地时钟"。
        if ($policy === 'standalone') {
            $state['reason_eval'] = $state['reason'];
            $state['open']        = true;
        }
        $delta = current_delta($policy, $state, $hold);
        $state['delta'] = $delta;
        // 独立授时 + 此刻判定不过 = 正在用自由运行的本地时钟授时
        $markLocal = ($policy === 'standalone' && $state['open'] === true
            && ($state['reason_eval'] ?? '') !== 'ok');
        @file_put_contents(STATE, json_encode($state, JSON_UNESCAPED_UNICODE | JSON_PRESERVE_ZERO_FRACTION), LOCK_EX);

        if ($state['open'] !== $open) {
            logline('gate ' . ($state['open'] ? 'OPEN' : 'CLOSED') . ' — ' . $state['reason']
                . ' (src=' . $state['source'] . ' last_age=' . ($state['last_age'] ?? '-') . 's)');
            $open = $state['open'];
        }
        if (abs($delta - $deltaShown) > 0.0005) {
            logline('manual offset ' . ($delta == 0.0 ? 'YIELDED/OFF' : sprintf('%+.1fs ACTIVE', $delta)));
            $deltaShown = $delta;
        }
    }

    $r = [$srv];
    $w = $e = null;
    if (@stream_select($r, $w, $e, 1) < 1) {
        continue;
    }

    $peer = '';
    $pkt  = @stream_socket_recvfrom($srv, 1500, 0, $peer);
    if ($pkt === false || $pkt === '') {
        continue;
    }

    if (!$open) {
        if ($mode === 'deny') {
            send_deny($srv, $pkt, $peer);
        }
        continue;
    }

    if (!$up) {
        $up = @stream_socket_client(UPSTREAM, $e1, $e2, 1.0);
        if (!$up) {
            continue;
        }
    }

    @stream_socket_sendto($up, $pkt);
    $rr = [$up];
    $ww = $ee = null;
    if (@stream_select($rr, $ww, $ee, 0, 300000)) {
        $resp = @stream_socket_recvfrom($up, 1500);
        if ($resp !== false && $resp !== '') {
            if ($delta != 0.0 && strlen($resp) >= 48) {
                $resp = shift_packet($resp, $delta);   // 手动校时：只改"授出去的时间"
            }
            if ($markLocal && strlen($resp) >= 48) {
                $resp = mark_local($resp);              // 无上游的独立授时：如实降级为 stratum 10
            }
            @stream_socket_sendto($srv, $resp, 0, $peer);
        }
    }
}
