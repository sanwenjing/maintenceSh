<?php
/**
 * /healthz —— 给 docker 探活与监控用，不需要口令。
 * 必须报三件事：版本、外部依赖（chronyd/上游/门控）是否就绪、/data 剩余空间。
 *
 * 独立授时模式（policy=standalone）下门是"按策略开着"的，这不等于健康：
 * status 会给 degraded，并明确 offset 是否为人为偏移——监控据此告警。
 */
require __DIR__ . '/lib.php';

$build = build_info();
$gate  = gate_state();
$tr    = tracking();
$free  = disk_free_mb('/data');
$off   = offset_state();
$policy = gate_policy();

$chronydUp = isset($tr['Stratum']) && $tr['Stratum'] !== '';
$checks = [
    'chronyd'    => $chronydUp,
    'gate_open'  => (bool) ($gate['open'] ?? false),
    'disk'       => $free > 50,
];

$ok = !in_array(false, $checks, true);

// 策略是独立授时、或有人为偏移，都算 degraded（服务可用，但时间不可信）
$degraded = ($policy === 'standalone') || $off['effective'] || $off['host_jump'];
$status   = !$ok ? 'failing' : ($degraded ? 'degraded' : 'ok');

$body = [
    'status'    => $status,
    'version'   => $build['version'] ?? 'unknown',
    'commit'    => $build['commit'] ?? 'unknown',
    'build_time' => $build['build_time'] ?? 'unknown',
    'checks'    => $checks,
    'policy'    => $policy,
    'manual'    => [
        'offset'          => round($off['delta'], 3),
        'effective'       => (bool) $off['effective'],
        'state'           => $off['state'],
        'pin'             => (bool) $off['pin'],
        'holdoff'         => $off['holdoff'],
        'set_at'          => $off['set_at'] ? date('c', $off['set_at']) : null,
        'set_by'          => $off['set_by'],
        'host_jump'       => (bool) $off['host_jump'],
    ],
    'gate'      => [
        'open'     => (bool) ($gate['open'] ?? false),
        'reason'   => $gate['reason'] ?? 'unknown',
        'reason_eval' => $gate['reason_eval'] ?? null,
        'source'   => $gate['source'] ?? '',
        'source_name' => $gate['source_name'] ?? '',
        'last_age' => $gate['last_age'] ?? null,
        'max_age'  => $gate['max_age'] ?? null,
        'failover_age' => $gate['failover_age'] ?? null,
        'quarantined'  => $gate['quarantined'] ?? [],
        'reported_at' => $gate['ts'] ?? 0,
        'stale_sec'   => isset($gate['ts']) ? max(0, time() - (int) $gate['ts']) : null,
    ],
    'chrony'    => [
        'stratum'     => $tr['Stratum'] ?? null,
        'reference'   => $tr['Reference ID'] ?? null,
        'leap'        => $tr['Leap status'] ?? null,
        'root_delay'  => $tr['Root delay'] ?? null,
    ],
    'disk_free_mb' => $free,
    'now'       => date('c'),
];

json_out($body, $ok ? 200 : 503);
