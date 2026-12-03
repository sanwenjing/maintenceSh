<?php
/**
 * 内核层封禁：iptables 自定义链 AIP_BLOCK。
 *
 * 为什么不是 dialplan / mod_blacklist：
 *   未认证的 INVITE 打到 sofia，407 在 dialplan 之前就回了，
 *   dialplan 里的检查根本走不到。要挡住它，只能在协议栈入口丢包。
 *
 * 只丢 SIP 信令端口（5060/5080），不丢 RTP：
 *   误封一个正在通话的 IP 时，他的语音还能继续，只是不能再发起新呼叫。
 *   这是短 TTL 之外的第二道保险。
 *
 * 状态活在核里，不落盘。容器重启规则就没了 —— 与"不存库"的约定一致。
 * 需要长期记住的名单放 Host 后台，不放这里。
 */
declare(strict_types=1);

const AIP_CHAIN = 'AIP_BLOCK';
const AIP_PORTS = [5060, 5080];

/** 跑一条 iptables，返回是否成功与输出 */
function aip_sh(string $args): array
{
    $out = [];
    $rc  = 0;
    @exec('iptables ' . $args . ' 2>&1', $out, $rc);
    return ['ok' => $rc === 0, 'out' => trim(implode("\n", $out)), 'rc' => $rc];
}

/** 建链并挂到 INPUT 首位。幂等，容器每次启动都会走一遍。 */
function aip_init(): bool
{
    if (!aip_sh('-n -L ' . AIP_CHAIN)['ok']) {
        aip_sh('-N ' . AIP_CHAIN);
    }
    // 这里刻意不做「链内自环」检查。nft 后端会把 INPUT 里 -j AIP_BLOCK 那条
    // 跳转也渲染进 -L 输出，看起来像链内自环，实际不是；用 -C 去探会误判成存在，
    // 一旦 -D 就会把封禁链和 INPUT 的挂接点一起摘掉，等于悄悄关掉封禁。

    if (!aip_sh('-C INPUT -j ' . AIP_CHAIN)['ok']) {
        aip_sh('-I INPUT 1 -j ' . AIP_CHAIN);
    }
    return aip_sh('-n -L ' . AIP_CHAIN)['ok'];
}

/** 四条规则：udp/tcp × 5060/5080 */
function aip_rules(string $ip): array
{
    $r = [];
    foreach (['udp', 'tcp'] as $proto) {
        foreach (AIP_PORTS as $port) {
            $r[] = '-s ' . $ip . '/32 -p ' . $proto . ' --dport ' . $port . ' -j DROP';
        }
    }
    return $r;
}

function aip_has(string $ip): bool
{
    $rules = aip_rules($ip);
    return aip_sh('-C ' . AIP_CHAIN . ' ' . $rules[0])['ok'];
}

/** 封；已存在等于续期，不重复插。返回是否四条都到位。 */
function aip_ban(string $ip): array
{
    $fail = [];
    foreach (aip_rules($ip) as $r) {
        if (aip_sh('-C ' . AIP_CHAIN . ' ' . $r)['ok']) {
            continue;
        }
        $x = aip_sh('-A ' . AIP_CHAIN . ' ' . $r);
        if (!$x['ok']) {
            $fail[] = $x['out'];
        }
    }
    return ['ok' => !$fail, 'out' => implode('; ', $fail)];
}

/** 解封，幂等；规则本来不存在也算成功。 */
function aip_unban(string $ip): bool
{
    foreach (aip_rules($ip) as $r) {
        aip_sh('-D ' . AIP_CHAIN . ' ' . $r);
    }
    return !aip_has($ip);
}

/** 当前链上所有被丢的源 IP，一次拿全，避免逐个 exec */
function aip_list(): array
{
    $x = aip_sh('-S ' . AIP_CHAIN);
    $set = [];
    foreach (explode("\n", $x['out']) as $line) {
        if (preg_match('#-s\s+([0-9a-fA-F:.]+)/32\b#', $line, $m) && strpos($line, '-j DROP') !== false) {
            $set[$m[1]] = true;
        }
    }
    return $set;
}
