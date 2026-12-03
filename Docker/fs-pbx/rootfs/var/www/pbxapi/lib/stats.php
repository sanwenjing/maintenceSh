<?php
/**
 * 封禁效果观测：每分钟采一次「门外丢了多少」和「门内进来多少」。
 *
 * 为什么两样都要采：
 *   只看 hit，不知道攻击是不是真在减少 —— 可能它在换 IP；
 *   只看 FreeSWITCH 日志，不知道被封那拨是不是还在敲门 —— DROP 之后就看不见了。
 *   两边一起看，差出来的那部分才是封禁的功劳。
 *
 * 为什么存增量不存累计：
 *   累计值是单调上升的斜线，画不出形状；增量才看得出「哪一分钟被打得最狠」。
 *
 * 为什么单独一个文件：
 *   blocklist.json 回答「现在谁被封」，本文件回答「历史发生了什么」，
 *   读写频率和生命周期都不一样，混在一起早晚互相拖累。
 *
 * 已知近似：
 *   invite 统计的是 FS 日志里行首为 `INVITE sip:` 的帧，包含我们主动外呼的那部分。
 *   正常业务外呼量很小（个位数每分钟），攻击时是几百上千，不影响趋势判断。
 */
declare(strict_types=1);

const ST_DATA      = PBXAPI_DATA . '/blocklist-stats.jsonl';
const ST_STATE     = PBXAPI_DATA . '/blocklist-stats-state.json';
const ST_FSLOG     = '/var/log/freeswitch/freeswitch.log';
const ST_KEEP_SEC  = 604800;    // 保留 7 天
const ST_MAX_BYTES = 2097152;   // 超过 2MB 裁一次，约 1.7 万行
const ST_READ_CAP  = 8388608;   // 单次最多读 8MB 日志增量，防止被刷爆时吃内存

/**
 * 链上累计丢包数。
 *
 * 必须带 -x：不加的话 iptables 会把 1234 显示成 1.2K，差分会失准。
 * AIP_BLOCK 是自定义链，每条规则各有一个计数器，链本身没有汇总，只能求和。
 */
function st_counters(): array
{
    $out = [];
    $rc  = 1;
    @exec('iptables -L ' . AIP_CHAIN . ' -v -x -n 2>/dev/null', $out, $rc);

    // 只认 target 为 DROP 的行。
    // nft 后端会把 INPUT 里那条 -j AIP_BLOCK 的跳转规则一并渲染进 -L 输出，
    // 它的计数是「所有进入 INPUT 的包」，不是「被丢掉的包」。
    // 把它算进来，曲线就变成流量图，与封禁无关了（实测会把几十万正常包记成拦截）。
    $pkts  = 0;
    $bytes = 0;
    foreach ($out as $line) {
        if (preg_match('/^\s*(\d+)\s+(\d+)\s+DROP\s+/', $line, $m)) {
            $pkts  += (int) $m[1];
            $bytes += (int) $m[2];
        }
    }

    return ['ok' => $rc === 0, 'pkts' => $pkts, 'bytes' => $bytes];
}

/**
 * FS 日志增量：这一分钟进来多少 INVITE、多少被 401 挡回。
 *
 * 日志会被 fs-pbx-logrotate.sh 切走，所以要同时记 inode 和偏移：
 * inode 变了说明换文件了，从头读；文件变小说明被截断，也从头读。
 */
function st_log_delta(array $prev): array
{
    $f = ST_FSLOG;
    if (!is_file($f)) {
        return ['invite' => 0, 'auth' => 0, 'state' => $prev];
    }

    $ino  = (int) @fileinode($f);
    $size = (int) @filesize($f);
    $off  = 0;
    if ((int) ($prev['ino'] ?? 0) === $ino && $size >= (int) ($prev['off'] ?? 0)) {
        $off = (int) $prev['off'];
    }
    if ($size - $off > ST_READ_CAP) {
        $off = $size - ST_READ_CAP;   // 落太多就只读尾巴，宁可少算也不炸内存
    }

    $fh = @fopen($f, 'rb');
    if (!$fh) {
        return ['invite' => 0, 'auth' => 0, 'state' => $prev];
    }
    fseek($fh, $off);
    $buf = (string) stream_get_contents($fh);
    $new = (int) ftell($fh);
    fclose($fh);

    return [
        'invite' => (int) (preg_match_all('/^INVITE sip:/mi', $buf) ?: 0),
        'auth'   => (int) (preg_match_all('/SIP\/2\.0 401/', $buf) ?: 0),
        'state'  => ['ino' => $ino, 'off' => $new],
    ];
}

/** 采一次，追加一行。返回本行内容。 */
function st_sample(): array
{
    $state = [];
    if (is_file(ST_STATE)) {
        $j = json_decode((string) @file_get_contents(ST_STATE), true);
        if (is_array($j)) {
            $state = $j;
        }
    }

    $c        = st_counters();
    $prevPkts = (int) ($state['pkts'] ?? 0);
    $prevByte = (int) ($state['bytes'] ?? 0);

    // 首次采样没有基线：此刻的累计值是这台机器在封禁链上攒下的存量，
    // 当成「这一分钟」会凭空冒出一根几十万的假尖峰。只记基线，增量给 0。
    $first = !is_file(ST_STATE);

    // 计数变小说明容器重启过（规则随内核一起没了），这一分钟不做差分，标 reset
    $reset = $c['ok'] && !$first && $c['pkts'] < $prevPkts;
    $dPkts = ($c['ok'] && !$reset && !$first) ? max(0, $c['pkts'] - $prevPkts) : 0;
    $dByte = ($c['ok'] && !$reset && !$first) ? max(0, $c['bytes'] - $prevByte) : 0;

    $l = st_log_delta(is_array($state['log'] ?? null) ? $state['log'] : []);

    $row = [
        'ts'     => time(),
        'hit'    => $dPkts,           // 本分钟被内核丢掉的包（门外）
        'bytes'  => $dByte,
        'invite' => $l['invite'],     // 本分钟进到 FreeSWITCH 的 INVITE（门内）
        'auth'   => $l['auth'],       // 其中被 401 挡回去的
        'total'  => $c['pkts'],       // 累计值，用来对账和发现重置
        'ipt'    => $c['ok'],
    ];
    if ($reset) {
        $row['reset'] = 1;
    }

    @file_put_contents(
        ST_DATA,
        json_encode($row, JSON_UNESCAPED_SLASHES) . "\n",
        FILE_APPEND | LOCK_EX
    );

    @file_put_contents(ST_STATE, json_encode([
        'pkts'  => $c['pkts'],
        'bytes' => $c['bytes'],
        'log'   => $l['state'],
    ]), LOCK_EX);

    if ((int) @filesize(ST_DATA) > ST_MAX_BYTES) {
        st_trim();
    }

    return $row;
}

/** 只留 7 天内、且最多 10080 行（7 天 × 1440 分钟） */
function st_trim(): void
{
    $lines = @file(ST_DATA, FILE_IGNORE_NEW_LINES | FILE_SKIP_EMPTY_LINES);
    if (!$lines) {
        return;
    }
    $cut  = time() - ST_KEEP_SEC;
    $keep = [];
    foreach ($lines as $ln) {
        $r = json_decode($ln, true);
        if (is_array($r) && (int) ($r['ts'] ?? 0) >= $cut) {
            $keep[] = $ln;
        }
    }
    if (count($keep) > 10080) {
        $keep = array_slice($keep, -10080);
    }
    @file_put_contents(ST_DATA, $keep ? implode("\n", $keep) . "\n" : '', LOCK_EX);
}

/**
 * 取最近 N 分钟的序列，按分钟对齐补零。
 *
 * 补零是为了画图：中间没人打的那几分钟也要有点，否则曲线会把时间轴压扁，
 * 看起来像「一直在被打」。
 */
function st_series(int $minutes): array
{
    $now    = time();
    $end    = intdiv($now, 60) * 60;
    $start  = $end - ($minutes - 1) * 60;
    $bucket = [];

    if (is_file(ST_DATA)) {
        $fh = @fopen(ST_DATA, 'rb');
        if ($fh) {
            while (($ln = fgets($fh)) !== false) {
                $r = json_decode(trim($ln), true);
                if (!is_array($r)) {
                    continue;
                }
                $ts = (int) ($r['ts'] ?? 0);
                if ($ts < $start) {
                    continue;
                }
                $k = intdiv($ts, 60) * 60;
                if (!isset($bucket[$k])) {
                    $bucket[$k] = ['ts' => $k, 'hit' => 0, 'invite' => 0, 'auth' => 0, 'ban' => 0];
                }
                $bucket[$k]['hit']    += (int) ($r['hit'] ?? 0);
                $bucket[$k]['invite'] += (int) ($r['invite'] ?? 0);
                $bucket[$k]['auth']   += (int) ($r['auth'] ?? 0);
            }
            fclose($fh);
        }
    }

    $series = [];
    for ($t = $start; $t <= $end; $t += 60) {
        $series[] = $bucket[$t] ?? ['ts' => $t, 'hit' => 0, 'invite' => 0, 'auth' => 0, 'ban' => 0];
    }
    return $series;
}

/** 汇总：门外、门内、拦截率、峰值 */
function st_summary(array $series): array
{
    $hit = 0;
    $invite = 0;
    $auth = 0;
    $peak = 0;
    $peakAt = 0;
    foreach ($series as $p) {
        $hit    += (int) $p['hit'];
        $invite += (int) $p['invite'];
        $auth   += (int) $p['auth'];
        if ((int) $p['hit'] > $peak) {
            $peak   = (int) $p['hit'];
            $peakAt = (int) $p['ts'];
        }
    }

    // 拦截率 = 门外 ÷ 门外加门内。分母是「能观测到的全部攻击量」，
    // 拿不到真分母（DROP 的包在进 FS 前就没了），这是最接近的近似。
    $seen = $hit + $invite;

    return [
        'hit'         => $hit,
        'invite'      => $invite,
        'auth'        => $auth,
        'block_ratio' => $seen > 0 ? round($hit / $seen, 4) : null,
        'peak'        => $peak,
        'peak_at'     => $peakAt,
    ];
}
