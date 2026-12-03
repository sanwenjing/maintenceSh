<?php
/**
 * 系统类接口：探针、概览。
 */
declare(strict_types=1);

function sys_ping(array $args): void
{
    $b = pbx_build();
    respond_ok([
        'version' => $b['version'],   // 契约版本：变了就意味着调用方要改
        'build'   => $b['build'],     // 这一版构建：用来核对线上跑的是哪个镜像
        'commit'  => $b['commit'],
        'time'    => $b['time'],
        'runtime' => pbx_runtime(),   // 部署自证：有没有 NET_ADMIN、是不是 host 网络
        'fs_up'   => fs_up(),
    ]);
}

function sys_status(array $args): void
{
    $up  = fs_up();
    $out = fs_cli('status', 3)['out'];

    $uptime = '';
    if (preg_match('/^UP\s+(.+)$/m', $out, $m)) {
        $uptime = trim($m[1]);
    }

    $calls = 0;
    $r     = fs_cli('show calls count', 3);
    if ($r['ok'] && preg_match('/(\d+)\s+total/', $r['out'], $m)) {
        $calls = (int) $m[1];
    }

    $extCount = 0;
    try {
        $st = db()->prepare("SELECT count(*) FROM v_extensions WHERE domain_uuid = ?");
        $st->execute([domain_uuid()]);
        $extCount = (int) $st->fetchColumn();
    } catch (Throwable $e) {
        // 概览页不该因为一次统计失败整页报错
    }

    $disk = '';
    $df   = [];
    @exec('df -h / 2>/dev/null | tail -1', $df);
    if (!empty($df[0])) {
        $cols = preg_split('/\s+/', trim($df[0]));
        $disk = $cols[2] . ' / ' . $cols[1] . '（' . ($cols[4] ?? '') . '）';
    }

    respond_ok([
        'fs_up'      => $up,
        'uptime'     => $uptime,
        'calls'      => $calls,
        'extensions' => $extCount,
        'disk'       => $disk,
        'version'    => pbx_build()['version'],
        'build'      => pbx_build()['build'],
    ]);
}
