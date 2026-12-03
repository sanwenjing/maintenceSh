<?php
/**
 * 安全：概览与事件流。
 *
 * 这里只如实吐事件，不做任何"是不是攻击"的判断——那是 Host 和 AI 的事。
 * PBX 判断错了会误封自己人，比不判断更糟。
 */
declare(strict_types=1);

function sec_log_path(): string
{
    return '/var/log/freeswitch/freeswitch.log';
}

/** 读日志尾部，避免大文件整读 */
function sec_tail(int $bytes = 262144): array
{
    $f = sec_log_path();
    if (!is_file($f) || !is_readable($f)) {
        return [];
    }
    $fp = @fopen($f, 'rb');
    if (!$fp) {
        return [];
    }
    $size = filesize($f);
    if ($size > $bytes) {
        fseek($fp, -$bytes, SEEK_END);
    }
    $raw = stream_get_contents($fp);
    fclose($fp);

    $lines = preg_split('/\r?\n/', (string) $raw);
    if ($size > $bytes && !empty($lines)) {
        array_shift($lines); // 第一行可能被截断，丢掉
    }
    return $lines;
}

/**
 * 从日志里抽认证失败。三种常见写法都认。
 * 返回时间正序的事件数组。
 */
function sec_parse_failed(): array
{
    $re = '/^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\.\d+.*?'
        . '(?:SIP auth challenge \((\w+)\)[^[]*\[([^\]]+)\][^0-9a-fA-F:.]*from ip ([0-9a-fA-F:.]+)'
        . '|Failed Incoming (\w+)[^0-9a-fA-F:.]*from ip ([0-9a-fA-F:.]+)'
        . '|SIP auth failure[^0-9a-fA-F:.]*\[([^\]]+)\][^0-9a-fA-F:.]*from ip ([0-9a-fA-F:.]+))/';

    $out = [];
    foreach (sec_tail() as $ln) {
        if (!preg_match($re, $ln, $m)) {
            continue;
        }
        $ts = $m[1];
        if (!empty($m[2])) {
            $method = $m[2];
            $user   = $m[3];
            $ip     = $m[4];
        } elseif (!empty($m[5])) {
            $method = $m[5];
            $user   = '';
            $ip     = $m[6];
        } else {
            $method = 'UNKNOWN';
            $user   = $m[7];
            $ip     = $m[8];
        }
        $out[] = [
            'ts'     => $ts,
            'method' => $method,
            'user'   => $user,
            'ip'     => $ip,
        ];
    }
    return $out;
}

function sec_summary(array $args): void
{
    $hours = req_int($_GET, 'hours', 24);
    $hours = max(1, min(168, $hours));
    $since = time() - $hours * 3600;

    $events = sec_parse_failed();
    $count  = 0;
    $byIp   = [];
    foreach ($events as $e) {
        if (strtotime($e['ts']) < $since) {
            continue;
        }
        $count++;
        $byIp[$e['ip']] = ($byIp[$e['ip']] ?? 0) + 1;
    }
    arsort($byIp);

    $top = [];
    foreach (array_slice($byIp, 0, 10, true) as $ip => $n) {
        $top[] = ['ip' => $ip, 'count' => $n];
    }

    // 零秒呼叫：接通了但 billsec=0，是盗打试探的典型特征
    $zero = 0;
    try {
        $st = db()->prepare("SELECT count(*) FROM v_xml_cdr WHERE domain_uuid = ? AND start_stamp >= to_timestamp(?) AND billsec = 0");
        $st->execute([domain_uuid(), $since]);
        $zero = (int) $st->fetchColumn();
    } catch (Throwable $e) {
    }

    respond_ok([
        'hours'       => $hours,
        'failed_auth' => $count,
        'top_ips'     => $top,
        'zero_bill'   => $zero,
        'log_readable' => is_readable(sec_log_path()),
    ]);
}

function sec_events(array $args): void
{
    $limit = req_int($_GET, 'limit', 100);
    $limit = max(1, min(500, $limit));

    $events = sec_parse_failed();
    $events = array_slice($events, -$limit);

    respond_ok(['items' => $events, 'total' => count($events)]);
}
