<?php
/**
 * 诊断：一台设备为什么注册不上（health）、最近发生了什么（events）、
 * 让它自己重来一次（reregister）。
 *
 * 边界是刻意划的：
 *   - 只做固定的几个动作，唯一的变量是"分机号"，且必须 ^\d{2,6}$；
 *     不接受命令片段，不存在第二条能进 shell 的路。
 *   - 日志永远先解析成结构化事件再返回，绝不原样吐行：原始行里有
 *     Authorization/nonce，也有扫描者的地址，原样给出去等于二次泄露。
 *   - 写动作（重注册）单独 scope diag，和 read 分开放，出事能只吊销这一把。
 */
declare(strict_types=1);

const DIAG_LOG = '/var/log/freeswitch/freeswitch.log';

/**
 * 分机号：只认 2-6 位纯数字。
 * health / events 从 query 取（$_GET），reregister 从路径取（$args），两边都收。
 */
function diag_ext(array $args): string
{
    $ext = (string) ($args['ext'] ?? '');
    if (!preg_match('/^\d{2,6}$/', $ext)) {
        throw new ApiError('bad_request', '分机号必须是 2-6 位数字');
    }
    return $ext;
}

/** 本机注册域（frp.example.com 这种）。查单台注册详情要用它拼 user@domain。 */
function diag_realm(): string
{
    static $r = null;
    if ($r !== null) {
        return $r;
    }
    $c = api_conf();
    $r = (string) ($c['domain'] ?? '');
    if ($r === '') {
        try {
            $st = db()->query("SELECT domain_name FROM v_domains WHERE domain_enabled = 'true' ORDER BY domain_name LIMIT 1");
            $r  = (string) ($st->fetchColumn() ?: '');
        } catch (Throwable $e) {
            $r = '';
        }
    }
    return $r;
}

/** internal profile 状态。profile 挂了所有分机都注册不上，这是体检第一项。 */
function diag_profile(): array
{
    $state = 'unknown';
    // 用 sofia status 的列表视图：一行一个 profile，末尾是 RUNNING (10) 这种状态。
    // 别用 "sofia status profile internal"，那是键值对格式，没有这行。
    $r = fs_cli('sofia status', 5);
    if ($r['ok']) {
        if (preg_match('/^\s*internal\s+profile\s+\S+\s+([A-Z]+)/m', $r['out'], $m)) {
            $state = $m[1];
        } elseif (stripos($r['out'], 'Invalid') !== false) {
            $state = 'down';
        } elseif (stripos($r['out'], 'RUNNING') !== false) {
            $state = 'RUNNING';
        }
    }
    return ['name' => 'internal', 'state' => $state, 'running' => $state === 'RUNNING'];
}

/**
 * 当前真正在册的注册，来自 sofia 内存注册表。
 *
 * 为什么不用 reg_map()（show registrations）：那是 sofia 的 sqlite 落盘表，
 * 记录会一直留到 expires，设备掉线后仍然"看着在线"。判断在不在线必须看内存表。
 * 为什么不带参数查询（reg <user>）：实测这个过滤不可靠，传 user@domain 也常回 0 条，
 * 所以整表拉下来自己按 User: 分块。
 */
function diag_reg_table(): array
{
    $r = fs_cli('sofia status profile internal reg', 6);
    if (!$r['ok'] || trim($r['out']) === '') {
        return [];
    }
    $out = [];
    foreach (preg_split('/\n\s*\n/', $r['out']) ?: [] as $block) {
        if (!preg_match('/^\s*User:\s*(\d+)@/m', $block, $m)) {
            continue;
        }
        $ext = $m[1];
        $d   = [];
        foreach (['Call-ID', 'User', 'Contact', 'Agent', 'Status', 'Ping-Status', 'Ping-Time', 'IP', 'Port', 'Auth-User', 'Auth-Realm'] as $k) {
            if (preg_match('/^\s*' . preg_quote($k, '/') . ':\s*(.+)$/m', $block, $mm)) {
                $d[$k] = trim($mm[1]);
            }
        }
        $out[$ext] = $d;
    }
    return $out;
}


/** 从 Status 行里抠有效期。返回 [剩余秒, 到期时间文本]。 */
function diag_expires(array $d): array
{
    $in = null;
    $at = '';
    $s  = (string) ($d['Status'] ?? '');
    if ($s !== '') {
        if (preg_match('/EXPSECS\((\d+)\)/', $s, $m)) {
            $in = (int) $m[1];
        }
        if (preg_match('/EXP\(([^)]+)\)/', $s, $m)) {
            $at = trim($m[1]);
        }
    }
    return [$in, $at];
}

/**
 * 读日志尾部。只看当前文件 + 最近一份轮转，旧的先读，保证时间正序。
 * 默认 3MB —— 比 sec_tail 的 256KB 大，因为一次要回看两小时。
 */
function diag_tail_lines(int $bytes = 3145728): array
{
    $files = [];
    if (is_file(DIAG_LOG)) {
        $files[] = DIAG_LOG;
    }
    $rot = glob(DIAG_LOG . '.*') ?: [];
    $rot = array_values(array_filter($rot, static fn($f) => is_file($f)));
    if (!empty($rot)) {
        usort($rot, static fn($a, $b) => filemtime($b) <=> filemtime($a));
        $files[] = $rot[0];
    }

    $all = [];
    foreach (array_reverse($files) as $f) {   // 轮转文件在前，当前文件在后
        $fp = @fopen($f, 'rb');
        if (!$fp) {
            continue;
        }
        $size = (int) filesize($f);
        if ($size > $bytes) {
            fseek($fp, -$bytes, SEEK_END);
        }
        $raw = (string) stream_get_contents($fp);
        fclose($fp);

        $lines = preg_split('/\r?\n/', $raw) ?: [];
        if ($size > $bytes && !empty($lines)) {
            array_shift($lines); // 第一行可能被截断
        }
        foreach ($lines as $l) {
            if ($l !== '') {
                $all[] = $l;
            }
        }
    }
    return $all;
}

function diag_classify(string $body): string
{
    if (stripos($body, 'SIP auth challenge (REGISTER)') !== false) {
        return 'auth_challenge';
    }
    if (stripos($body, 'SIP auth challenge (INVITE)') !== false) {
        return 'auth_challenge_invite';
    }
    if (preg_match('/(?:Failed|Failure)[^.]{0,40}(?:[Rr]egist)/', $body)) {
        return 'register_failed';
    }
    if (preg_match('/\bUnregistered\b|unregister/i', $body)) {
        return 'unregistered';
    }
    if (preg_match('/\bRegistered\b/', $body)) {
        return 'registered';
    }
    if (preg_match('/wrong password|authentication (?:failure|failed)|bad password/i', $body)) {
        return 'bad_password';
    }
    if (preg_match('/no such user|unknown user|user not found/i', $body)) {
        return 'unknown_user';
    }
    if (stripos($body, 'sofia_reg') !== false) {
        return 'reg';
    }
    return 'other';
}

/** 打码：认证头、nonce、response 一律不留原文 */
function diag_clean(string $s): string
{
    $s = (string) preg_replace('/\b(Authorization|Proxy-Authorization|WWW-Authenticate|Proxy-Authenticate):[^\r\n]*/i', '$1: **', $s);
    $s = (string) preg_replace('/\b(nonce|cnonce|response|opaque)=("?)[^",;.\s]+("?)/i', '$1=**', $s);
    $s = trim((string) preg_replace('/\s+/', ' ', $s));
    return mb_strlen($s) > 300 ? mb_substr($s, 0, 300) . '...' : $s;
}

/** 按分机号过滤日志并解析成事件，时间正序，不截断（截断交给调用方）。 */
function diag_events_build(string $ext, int $minutes): array
{
    $cut = time() - max(1, $minutes) * 60;
    $re  = '/^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\.\d+\s+(?:\d+(?:\.\d+)?%\s+)?\[(\w+)\]\s+\S+\s+(.*)$/';
    $who = '/' . $ext . '@[A-Za-z0-9.\-]+/';

    $out = [];
    foreach (diag_tail_lines() as $ln) {
        if (!preg_match($who, $ln)) {
            continue;
        }
        if (!preg_match($re, $ln, $m)) {
            continue;
        }
        $ts = strtotime($m[1]);
        if ($ts === false || $ts < $cut) {
            continue;
        }
        $out[] = [
            'ts'    => $ts,
            'time'  => $m[1],
            'level' => $m[2],
            'type'  => diag_classify($m[3]),
            'text'  => diag_clean($m[3]),
        ];
    }
    return $out;
}

/**
 * 注册体检。verdict 只给七种值，含义写死：
 *   ok / not_registered / auth_loop / auth_failed / never_seen /
 *   stale_registration / profile_down
 */
function diag_health(array $args): void
{
    $ext    = diag_ext($args + $_GET);
    $realm  = diag_realm();
    $prof   = diag_profile();
    $regs   = diag_reg_table();
    $online = isset($regs[$ext]);
    $d      = $regs[$ext] ?? [];
    $dbRow  = reg_map(true)[$ext] ?? [];   // 落盘表里的记录，只用来对照"是不是僵尸"
    [$expIn, $expAt] = diag_expires($d);

    $proto = '';
    $nat   = '';
    if (isset($d['Status']) && preg_match('/Registered\(([^)]*)\)(?:\(([^)]*)\))?/i', (string) $d['Status'], $m)) {
        $proto = $m[1];
        $nat   = $m[2] ?? '';
    }

    $all    = diag_events_build($ext, 120);
    $counts = $all ? array_count_values(array_column($all, 'type')) : [];
    $recent = array_slice($all, -5);

    $hints = [];
    if (!$prof['running']) {
        $verdict = 'profile_down';
        $hints[] = 'internal profile 没在跑，所有分机都会注册不上；先把语音服务重启起来。';
    } elseif ($online) {
        $ping = (string) ($d['Ping-Status'] ?? '');
        if ($ping !== '' && stripos($ping, 'Reachable') === false) {
            $verdict = 'stale_registration';
            $hints[] = '注册记录在，但 OPTIONS 探活不通：设备可能已经下线或断网，这是一条僵尸注册；打过去会响两声就断。';
        } else {
            $verdict = 'ok';
        }
    } else {
        $auth = (int) ($counts['auth_challenge'] ?? 0);
        $fail = (int) ($counts['register_failed'] ?? 0) + (int) ($counts['bad_password'] ?? 0);
        if (!empty($dbRow)) {
            $verdict = 'stale_registration';
            $exp = (int) ($dbRow['expires'] ?? 0);
            $hints[] = '落盘的注册记录还在（' . ($exp ? date('H:i:s', $exp) : '?') . ' 过期），但内存注册表里已经没有它：设备实际掉线了，打过去会响两声就断。';
        } elseif ($auth > 0) {
            $verdict = 'auth_loop';
            $hints[] = "近 2 小时有 {$auth} 次 REGISTER 质询但没变成注册：包到了、PBX 也回了 401，卡在回包到不了设备（NAT 后不带 rport）或密码不对。";
            $hints[] = '本机 0.97 起已开 NDLB-force-rport；先核对设备上的鉴权用户名/密码，再看 /api/v1/diag/events 的明细。';
        } elseif ($fail > 0) {
            $verdict = 'auth_failed';
            $hints[] = '有注册失败记录，多半是密码或鉴权用户名不对。';
        } elseif (empty($all)) {
            $verdict = 'never_seen';
            $hints[] = '近 2 小时日志里没有这台设备的任何记录：包没到（服务器地址、网络、或设备侧未使能用户）。';
        } else {
            $verdict = 'not_registered';
            $hints[] = '有零星记录但没有成功注册，看 /api/v1/diag/events 里最后的几条。';
        }
    }

    respond_ok([
        'ext'           => $ext,
        'realm'         => $realm,
        'checked_at'    => time(),
        'profile'       => $prof,
        'registered'    => $online,
        'contact'       => $d['Contact'] ?? (string) ($dbRow['contact'] ?? ''),
        'ip'            => $d['IP'] ?? (string) ($dbRow['ip'] ?? ''),
        'port'          => isset($d['Port']) ? (int) $d['Port'] : (int) ($dbRow['port'] ?? 0),
        'proto'         => $proto !== '' ? $proto : (string) ($dbRow['proto'] ?? ''),
        'db_record'     => !empty($dbRow),   // 落盘表里还有，但内存里没有 = 僵尸注册
        'user_agent'    => $d['Agent'] ?? '',
        'nat'           => $nat,
        'expires_at'    => $expAt,
        'expires_in'    => $expIn,
        'ping_status'   => $d['Ping-Status'] ?? '',
        'ping_ms'       => isset($d['Ping-Time']) ? (float) $d['Ping-Time'] : null,
        'events_2h'     => $counts,
        'recent_events' => $recent,
        'verdict'       => $verdict,
        'hints'         => $hints,
    ]);
}

function diag_events(array $args): void
{
    $ext     = diag_ext($args + $_GET);
    $minutes = max(1, min(1440, req_int($_GET, 'minutes', 30)));
    $limit   = max(1, min(200, req_int($_GET, 'limit', 50)));

    $all   = diag_events_build($ext, $minutes);
    $items = array_slice($all, -$limit);

    respond_ok([
        'ext'     => $ext,
        'minutes' => $minutes,
        'items'   => $items,
        'total'   => count($all),
        'shown'   => count($items),
    ]);
}

/**
 * 让设备自己重注册：给 Contact 发 check-sync NOTIFY，并清掉旧注册记录。
 * reboot=true 时带 reboot 标记（话机会重启再注册，华为 ONU 的语音口也认这个）。
 */
function diag_reregister(array $args): void
{
    $ext    = diag_ext($args + $_GET);
    $body   = body_json();
    $reboot = !empty($body['reboot']);
    $realm  = diag_realm();

    $regs = diag_reg_table();
    if (!isset($regs[$ext])) {
        throw new ApiError('not_registered', "分机 $ext 当前没有注册（内存注册表里没有），没有可用的 Contact；请先在设备上重发注册或检查网络", 409);
    }

    $cmd = 'sofia profile internal flush_inbound_reg ' . $ext . '@' . $realm . ($reboot ? ' reboot' : '');
    $r   = fs_cli($cmd, 8);

    audit('诊断：让设备重注册', [
        'ext'    => $ext,
        'reboot' => $reboot,
        'ok'     => $r['ok'],
        'out'    => substr(trim($r['out']), 0, 200),
    ], $r['ok']);

    if (!$r['ok'] || stripos($r['out'], 'Invalid') !== false) {
        throw new ApiError('upstream_error', 'fs_cli 执行失败：' . trim($r['out']), 502);
    }

    respond_ok([
        'ext'         => $ext,
        'reboot'      => $reboot,
        'notify_sent' => true,
        'detail'      => trim($r['out']) !== '' ? trim($r['out']) : 'ok',
        'next'        => '设备收到 check-sync 后 10-30 秒内会重新注册，用 /api/v1/diag/health 复查',
    ]);
}
