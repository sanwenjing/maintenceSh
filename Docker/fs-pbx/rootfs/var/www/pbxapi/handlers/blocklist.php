<?php
/**
 * 封禁名单：落在内核 iptables 链 AIP_BLOCK 上，不落库。
 *
 * 为什么是 iptables 而不是 dialplan：未认证的 INVITE 在 sofia 回 407 时
 * 还没进 dialplan，任何拨号方案里的检查都走不到。只有协议栈入口的丢包
 * 才拦得住扫描。
 *
 * 落盘约定：iptables 规则活在核里、不落盘，容器重启即空；但名单记账落在
 * data/blocklist.json，为的是重启后能和空链对账、把过期记录清掉。
 * 所以「不落盘」说的是规则，不是这个文件不写。
 *
 * TTL 由本文件负责，iptables 不认过期：过期项靠 bl_gc() 删掉，
 * 容器 crontab 每分钟触发一次（bin/blocklist-gc.php）。
 *
 * 本文件只回答"谁现在不能进来"，不判断"谁该被封"。判断在 Host。
 */
declare(strict_types=1);

require_once __DIR__ . '/../lib/ipt.php';

const BL_DATA     = PBXAPI_DATA . '/blocklist.json';
const BL_TTL_MIN  = 300;    // 最短 5 分钟：误封的最坏代价
const BL_TTL_MAX  = 86400;  // 单次最长 24 小时
const BL_CAP      = 500;    // 名单上限，防止被灌爆

/** 读当前名单（ip => [expire,ttl,reason,at]） */
function bl_load(): array
{
    if (!is_file(BL_DATA)) {
        return [];
    }
    $j = json_decode((string) @file_get_contents(BL_DATA), true);
    return is_array($j) ? $j : [];
}

function bl_store(array $m): void
{
    @file_put_contents(
        BL_DATA,
        json_encode($m, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES),
        LOCK_EX
    );
    @chmod(BL_DATA, 0640);
}

/**
 * 对账 + 清过期，返回删掉的条数。
 *
 * 两种情况都删记录：
 *   1) 过期了 —— 删规则、删记录；
 *   2) 记录还在但链上没有（容器重启过，规则随内核一起没了）——
 *      只删记录。这样 GET 报出来的永远是"核里真的在封谁"，
 *      不会出现页面显示封着、实际放行的假象。
 */
function bl_gc(array &$m, bool $save = true): int
{
    if (!$m) {
        return 0;
    }
    $now  = time();
    $live = aip_list();
    $n    = 0;
    foreach ($m as $ip => $v) {
        if ((int) ($v['expire'] ?? 0) <= $now) {
            aip_unban($ip);
            unset($m[$ip]);
            $n++;
        } elseif (!isset($live[$ip])) {
            unset($m[$ip]);
            $n++;
        }
    }
    if ($n > 0 && $save) {
        bl_store($m);
    }
    return $n;
}

function bl_ip_ok(string $ip): bool
{
    return filter_var($ip, FILTER_VALIDATE_IP) !== false;
}

/** GET /api/v1/blocklist —— 当前生效的名单 */
function bl_index(array $args): void
{
    aip_init();

    $m = bl_load();
    $n = bl_gc($m);
    if ($n > 0) {
        bl_store($m);
    }

    $now   = time();
    $items = [];
    foreach ($m as $ip => $v) {
        $items[] = [
            'ip'     => $ip,
            'reason' => (string) ($v['reason'] ?? ''),
            'ttl'    => (int) ($v['ttl'] ?? 0),
            'left'   => max(0, (int) ($v['expire'] ?? 0) - $now),
            'at'     => (int) ($v['at'] ?? 0),
        ];
    }
    usort($items, static fn(array $a, array $b): int => $b['at'] <=> $a['at']);

    respond_ok([
        'items'   => $items,
        'total'   => count($items),
        'cap'     => BL_CAP,
        'ttl_min' => BL_TTL_MIN,
        'ttl_max' => BL_TTL_MAX,
        'backend' => 'iptables',
    ]);
}

/** POST /api/v1/blocklist —— 封一个来源 */
function bl_create(array $args): void
{
    $b = body_json();

    $ip = req_str($b, 'ip', 64);
    if (!bl_ip_ok($ip)) {
        throw new ApiError('bad_request', '不是合法的 IP 地址');
    }

    $ttl = req_int($b, 'ttl', 0);
    if ($ttl <= 0) {
        $ttl = BL_TTL_MIN;
    }
    $ttl = max(BL_TTL_MIN, min(BL_TTL_MAX, $ttl));

    $reason = req_str($b, 'reason', 200, false);

    aip_init();

    $m = bl_load();
    bl_gc($m);

    if (!isset($m[$ip]) && count($m) >= BL_CAP) {
        throw new ApiError('too_many', '名单已满（上限 ' . BL_CAP . ' 条），请先解封或等过期', 429);
    }

    // 先让内核认，再记账：反过来会出现"记录里封了、实际没封"
    $r = aip_ban($ip);
    if (!$r['ok']) {
        throw new ApiError('ipt_failed', '写入防火墙失败：' . $r['out'], 503);
    }

    $now   = time();
    $was   = isset($m[$ip]);
    $m[$ip] = [
        'expire' => $now + $ttl,
        'ttl'    => $ttl,
        'reason' => $reason,
        'at'     => $now,
    ];
    bl_store($m);

    audit('blocklist_add', ['ip' => $ip, 'ttl' => $ttl, 'reason' => $reason, 'refresh' => $was]);

    respond_ok([
        'ip'      => $ip,
        'ttl'     => $ttl,
        'expire'  => $now + $ttl,
        'added'   => true,
        'refresh' => $was,
    ]);
}

/** DELETE /api/v1/blocklist/{ip} —— 解封，幂等 */
function bl_delete(array $args): void
{
    $ip = (string) ($args['ip'] ?? '');
    if (!bl_ip_ok($ip)) {
        throw new ApiError('bad_request', '不是合法的 IP 地址');
    }

    $m   = bl_load();
    $had = isset($m[$ip]);
    unset($m[$ip]);

    aip_init();
    aip_unban($ip);
    bl_store($m);

    audit('blocklist_del', ['ip' => $ip, 'was' => $had]);

    respond_ok(['ip' => $ip, 'removed' => $had]);
}


/**
 * GET /api/v1/blocklist/stats —— 封禁效果曲线。
 *
 * 返回的是「每分钟增量」而不是累计值：累计值画出来是条斜线，看不出形状。
 * hit 是门外（内核丢的），invite 是门内（FreeSWITCH 收到的），
 * 两者对照才分得清「封住了」和「攻击自己停了」。
 */
function bl_stats(array $args): void
{
    require_once __DIR__ . '/../lib/stats.php';

    $w   = (string) ($args['window'] ?? ($_GET['window'] ?? '1h'));
    $map = ['1h' => 60, '6h' => 360, '24h' => 1440];
    if (!isset($map[$w])) {
        throw new ApiError('bad_request', 'window 只支持 1h / 6h / 24h');
    }

    $series  = st_series($map[$w]);
    $summary = st_summary($series);

    // 顺手带上「现在真封着几个」，省得调用方再打一次 /blocklist
    $summary['banned'] = count(bl_load());

    respond_ok([
        'window'  => $w,
        'bucket'  => 60,
        'points'  => count($series),
        'series'  => $series,
        'summary' => $summary,
    ]);
}
