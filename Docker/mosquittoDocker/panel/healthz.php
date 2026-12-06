<?php
declare(strict_types=1);
require __DIR__ . '/lib.php';

header('Content-Type: application/json; charset=utf-8');
header('Cache-Control: no-store');

$broker = 'fail';
$detail = '';

if (admin_pass() !== '') {
    [$code, $out] = run_cmd('/usr/bin/mosquitto_sub', [
        '-h', MQTT_HOST, '-p', (string)MQTT_PORT,
        '-u', panel_user(), '-P', admin_pass(),
        '-t', '$SYS/broker/version', '-C', '1', '-W', '2',
    ], 4);
    if ($code === 0 && strpos($out, 'mosquitto version') !== false) {
        $broker = 'ok';
    } else {
        $detail = substr($out, 0, 120);
    }
}

echo json_encode([
    'panel'  => 'ok',
    'broker' => $broker,
    'detail' => $detail,
    'pid'    => getmypid(),
], JSON_UNESCAPED_UNICODE);
