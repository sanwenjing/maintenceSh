#!/usr/bin/env php
<?php
/**
 * 清理过期封禁。由容器 crontab 每分钟调用一次。
 *
 * iptables 没有 TTL 概念，过期这件事只能由外面负责；
 * 放在 cron 里而不是只在 API 请求时清，是为了"没人访问也在按时解封"。
 * 顺带对账：容器重启后规则全没了，这里把过时的记录一并清掉。
 */
declare(strict_types=1);

require dirname(__DIR__) . '/lib/core.php';
require dirname(__DIR__) . '/lib/util.php';
require dirname(__DIR__) . '/handlers/blocklist.php';

$m = bl_load();
$n = bl_gc($m, true);

if ($n > 0) {
    echo date('Y-m-d H:i:s') . " 解除封禁 {$n} 条\n";
}
