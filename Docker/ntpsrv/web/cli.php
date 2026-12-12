<?php
/**
 * 命令行入口：entrypoint 与排障用。
 *   init      建库 + 渲染配置（首次启动）
 *   boot      每次容器启动：重新生成恢复码并打印（只留最新一把）
 *   recovery  打印当前恢复码（不重启、不改服务，忘记密码时用它）
 *   sync-env  把环境变量里的默认阈值落库（仅当库里没有时）
 *   render    重新渲染 chrony 配置
 */
require __DIR__ . '/lib.php';

$cmd = $argv[1] ?? '';

switch ($cmd) {
    case 'init':
        db();
        render_config();
        auth_load();                 // 没有就建，并写下 setup_deadline
        @mkdir('/data/session', 0700, true);
        echo "db ready, config rendered\n";
        break;

    case 'boot':
        $a = auth_load();
        $a['recovery'] = recovery_new();     // 每次启动换新：旧码自动作废
        auth_save($a);
        @mkdir('/data/session', 0700, true);
        echo "\n";
        echo "==================================================================\n";
        echo "  恢复码（忘记密码时用它登录，输入到密码框即可）：\n";
        echo "      " . $a['recovery'] . "\n";
        echo "  每次容器启动都会换新，只保留这一把。随时可查：\n";
        echo "      docker exec ntpsrv php83 /html/cli.php recovery\n";
        echo "==================================================================\n";
        if (($a['hash'] ?? '') === '') {
            $left = max(0, (int) $a['setup_deadline'] - time());
            echo "  尚未设置密码：{$left} 秒内可在网页上免密设置，超时需用上面的恢复码。\n";
            echo "==================================================================\n";
        }
        if (gate_policy() === 'standalone') {
            $o = manual_offset();
            echo "  [警告] 当前是独立授时模式：上游失联也照常授时（stratum 10）。\n";
            if (abs($o['delta']) >= 0.0005) {
                echo sprintf("  [警告] 另有手动偏移 %+.1f 秒（%s）。\n", $o['delta'], $o['pin'] ? '强制生效' : '未同步时生效');
            }
            echo "==================================================================\n";
        }
        echo "\n";
        break;

    case 'recovery':
        $a = auth_load();
        echo $a['recovery'] . "\n";
        break;

    case 'policy':
        // 启动时把库里的策略落到 chrony 运行时（strict 顺带清掉历史残留的 Δ）
        $p = gate_policy();
        set_setting('gate_policy', $p);
        echo apply_policy() . "\n";
        break;

    case 'sync-env':
        $env = getenv('GATE_MAX_AGE');
        if ($env !== false && (int) $env >= 16 && setting('gate_max_age') === '') {
            set_setting('gate_max_age', (string) (int) $env);
        }
        echo "ok\n";
        break;

    case 'render':
        render_config();
        echo "rendered\n";
        break;

    default:
        fwrite(STDERR, "usage: cli.php init|boot|recovery|sync-env|render\n");
        exit(1);
}
