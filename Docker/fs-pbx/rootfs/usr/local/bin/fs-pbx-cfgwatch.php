<?php
/**
 * fs-pbx-cfgwatch —— 配置变更即时生效的常驻进程
 *
 * 原理：
 *   1. PostgreSQL 上对关键配置表挂了触发器，任何写操作都会 pg_notify('fs_pbx_cfg', ...)
 *   2. 本进程 LISTEN 这个频道，阻塞等待（不轮询、空闲时不占 CPU）
 *   3. 收到通知后去抖 250ms（连点保存只跑一次），再执行 sync-conf --reload
 *
 * 覆盖范围：拨号方案、分机、分机变量、语音信箱、域设置 —— 也就是后台能改的、写库的那部分。
 * 不覆盖：vars.xml（端口/公网IP/编码/回铃）与 SIP profile 参数，这两类要重启，别指望热更。
 */

$host = getenv('FPBX_DB_HOST') ?: '127.0.0.1';
$name = getenv('FPBX_DB_NAME') ?: 'fusionpbx';
$user = getenv('FPBX_DB_USER') ?: 'fusionpbx';
$pass = getenv('FPBX_DB_PASS') ?: 'fpbx_local_only';
$dsn  = "pgsql:host={$host};dbname={$name}";

const CHANNEL = 'fs_pbx_cfg';

function ts(): string { return date('Y-m-d H:i:s'); }

function logline(string $s): void {
    fwrite(STDOUT, '[' . ts() . '] ' . $s . PHP_EOL);
}

/** 建触发器和函数（幂等），失败不致命 */
function ensure_triggers(PDO $pdo): void {
    $fn = <<<'SQL'
CREATE OR REPLACE FUNCTION fs_pbx_cfg_notify() RETURNS trigger AS $$
BEGIN
  PERFORM pg_notify('fs_pbx_cfg', TG_TABLE_NAME || ':' || TG_OP);
  RETURN NULL;
END;
$$ LANGUAGE plpgsql;
SQL;
    $pdo->exec($fn);

    $tables = ['v_dialplans', 'v_dialplan_details',
               'v_extensions', 'v_extension_users', 'v_extension_settings', 'v_devices',
               'v_gateways',
               'v_voicemails', 'v_destinations', 'v_domain_settings', 'v_default_settings'];

    foreach ($tables as $t) {
        $chk = $pdo->prepare(
            "SELECT 1 FROM pg_trigger WHERE tgname = :n AND tgrelid = to_regclass(:t)"
        );
        $chk->execute([':n' => "fs_pbx_cfg_trg_{$t}", ':t' => $t]);
        if ($chk->fetchColumn()) {
            continue;
        }
        $ok = $pdo->prepare("SELECT to_regclass(:t)");
        $ok->execute([':t' => $t]);
        if (!$ok->fetchColumn()) {
            continue; // 表不存在（版本差异），跳过
        }
        $pdo->exec("CREATE TRIGGER fs_pbx_cfg_trg_{$t}
                    AFTER INSERT OR UPDATE OR DELETE ON {$t}
                    FOR EACH STATEMENT EXECUTE FUNCTION fs_pbx_cfg_notify()");
        logline("触发器已安装：{$t}");
    }
}

function connect(string $dsn, string $user, string $pass): PDO {
    $pdo = new PDO($dsn, $user, $pass, [
        PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
        PDO::ATTR_TIMEOUT => 5,
    ]);
    // 长时间空闲的 LISTEN 连接要做保活，否则防火墙/NAT 会切掉
    $pdo->exec("SET tcp_keepalives_idle = 30");
    $pdo->exec("SET tcp_keepalives_interval = 10");
    $pdo->exec("SET tcp_keepalives_count = 3");
    return $pdo;
}

$pdo = null;
$backoff = 1;

while (true) {
    try {
        if ($pdo === null) {
            $pdo = connect($dsn, $user, $pass);
            ensure_triggers($pdo);
            $pdo->exec('LISTEN ' . CHANNEL);
            $backoff = 1;
            // 断线期间的通知会丢，重连后补一次全量同步（无变更时 sync-conf 不会白跑）
            if (!empty($GLOBALS['connected_before'])) {
                logline('重连成功，补做一次全量同步');
                exec('flock -n /run/fs-pbx-sync.lock php /usr/local/bin/fs-pbx-sync-conf.php --reload >/dev/null 2>&1');
            }
            $GLOBALS['connected_before'] = true;
            logline('已开始监听 ' . CHANNEL . '（改动即生效）');
        }

        $note = $pdo->pgsqlGetNotify(PDO::FETCH_ASSOC, 15000);

        if ($note === false) {
            // 只是超时，顺手探活
            $pdo->query('SELECT 1');
            continue;
        }

        // 去抖：把紧随其后的一串通知一起吃掉
        usleep(250000);
        $last = $note['payload'] ?? '';
        while (($n2 = $pdo->pgsqlGetNotify(PDO::FETCH_ASSOC, 50)) !== false) {
            $last = $n2['payload'] ?? $last;
        }

        logline('收到变更 ' . $last . '，开始同步');
        $out = [];
        $rc = 0;
        exec('flock -n /run/fs-pbx-sync.lock php /usr/local/bin/fs-pbx-sync-conf.php --reload 2>&1', $out, $rc);
        if ($rc !== 0) {
            logline('同步失败（rc=' . $rc . '）：' . implode(' | ', array_slice($out, -3)));
        } else {
            $tail = array_values(array_filter($out, function ($l) {
                return strpos($l, 'sync-conf') !== false;
            }));
            logline(implode(' | ', $tail) ?: '同步完成');
        }

        // 网关是例外：reloadxml 只是读进内存，新建/改动的网关要 rescan 才会注册上去。
        // 这一步让"外线网关建好后自动生效"，不需要重启服务。
        if (strpos($last, 'v_gateways') !== false) {
            $g = [];
            $grc = 0;
            exec('fs_cli -x "sofia profile external rescan" 2>&1', $g, $grc);
            logline('网关变更，已 rescan external：' . trim(implode(' ', $g)));
        }
    } catch (Throwable $e) {
        logline('连接异常，' . $backoff . ' 秒后重连：' . $e->getMessage());
        $pdo = null;
        sleep($backoff);
        $backoff = min($backoff * 2, 30);
    }
}
