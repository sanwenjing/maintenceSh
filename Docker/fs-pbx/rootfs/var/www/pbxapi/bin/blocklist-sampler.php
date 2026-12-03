#!/usr/bin/env php
<?php
/**
 * 每分钟采一次封禁效果。由容器 crontab 调用，和 blocklist-gc.php 同频。
 *
 * 之所以放 cron 而不是只在 API 请求时算：
 * 没人访问的那几分钟恰恰是最该被记录的时候 —— 被扫的时候没人看面板。
 *
 * 输出保持极简：cron 重定向到 /dev/null，只有异常才值得留痕。
 */
declare(strict_types=1);

require dirname(__DIR__) . '/lib/core.php';
require dirname(__DIR__) . '/lib/util.php';
require dirname(__DIR__) . '/lib/ipt.php';
require dirname(__DIR__) . '/lib/stats.php';

$r = st_sample();

if (!($r['ipt'] ?? false)) {
    fwrite(STDERR, date('Y-m-d H:i:s') . " iptables 不可用（缺 NET_ADMIN？），本分钟门外数据记为 0\n");
    exit(1);
}

if (($r['hit'] ?? 0) > 0 || !empty($r['reset'])) {
    echo date('Y-m-d H:i:s')
        . ' 门外丢包 ' . $r['hit']
        . ' / 门内 INVITE ' . $r['invite']
        . (!empty($r['reset']) ? '（检测到重置，差分跳过）' : '')
        . "\n";
}
