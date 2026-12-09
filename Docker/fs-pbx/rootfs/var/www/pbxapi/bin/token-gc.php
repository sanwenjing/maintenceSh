#!/usr/bin/env php
<?php
/**
 * 清掉令牌表里已经死透的记录。由容器 crontab 每天调用一次。
 *
 * 为什么要删而不是只标记：临时令牌是"发一把、用几天、丢掉"的东西，
 * 只标记不删，tokens.json 会随每次签发一直变大，几年后是一坨谁也不敢动的历史。
 *
 * 删除条件（两条都要满足）：
 *   1) 已经不是 active（revoked / grace 过期），或者 active 但早就过了 expires
 *   2) 死掉超过留档期：revoked 留 90 天、过期留 30 天
 * 留档是为了"上周谁撤了哪把"还能查；超过就不再有价值。
 *
 * 只删自己的记录文件，不碰审计（audit.jsonl 另行轮转）。
 */
declare(strict_types=1);

if (PHP_SAPI !== 'cli') {
    http_response_code(404);
    exit('Not Found');
}

require dirname(__DIR__) . '/lib/core.php';
require dirname(__DIR__) . '/lib/auth.php';

const GC_REVOKED_KEEP = 90 * 86400;
const GC_EXPIRED_KEEP = 30 * 86400;

$now  = time();
$drop = 0;

with_token_lock(function (array &$d) use ($now, &$drop) {
    $keep = [];
    foreach ($d['tokens'] as $t) {
        $dead = max((int) ($t['expires'] ?? 0), (int) ($t['grace_until'] ?? 0));
        $st   = (string) ($t['status'] ?? '');

        if ($st === 'revoked') {
            // 吊销时间没单独记，用 expires 当基准；没有就按 created
            $base = (int) ($t['expires'] ?? 0) ?: (int) ($t['created'] ?? 0);
            if ($base > 0 && $base < $now - GC_REVOKED_KEEP) {
                $drop++;
                continue;
            }
        } elseif ($st === 'active' && $dead < $now - GC_EXPIRED_KEEP) {
            // 早就过期却仍是 active：直接删掉，别占着"有效令牌上限"的判定
            $drop++;
            continue;
        }

        $keep[] = $t;
    }
    $d['tokens'] = array_values($keep);
});

// cron 以 root 跑，写出来的文件归 root，php-fpm(nginx) 就改不动了
if (function_exists('posix_geteuid') && posix_geteuid() === 0) {
    @chown(PBXAPI_DATA . '/tokens.json', 'nginx');
    @chgrp(PBXAPI_DATA . '/tokens.json', 'nginx');
    @chmod(PBXAPI_DATA . '/tokens.json', 0660);
}

if ($drop > 0) {
    echo date('Y-m-d H:i:s') . " 清理令牌记录 {$drop} 条\n";
}
