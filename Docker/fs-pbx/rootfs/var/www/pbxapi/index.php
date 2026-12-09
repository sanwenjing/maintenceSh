<?php
/**
 * PBX API 入口。
 *
 * 所有 /api/ 请求由 nginx 转发到这里。这里只做三件事：
 * 匹配路由、校验身份、调用 handler。
 *
 * 路由表是唯一真相源：分发、openapi.json、help 都从它来。
 */
declare(strict_types=1);

ini_set('display_errors', '0');
error_reporting(E_ALL);

require __DIR__ . '/lib/core.php';
require __DIR__ . '/lib/auth.php';
require __DIR__ . '/lib/db.php';
require __DIR__ . '/lib/util.php';

require __DIR__ . '/handlers/system.php';
require __DIR__ . '/handlers/extensions.php';
require __DIR__ . '/handlers/cdr.php';
require __DIR__ . '/handlers/recording.php';
require __DIR__ . '/handlers/sms.php';
require __DIR__ . '/handlers/security.php';
require __DIR__ . '/handlers/blocklist.php';
require __DIR__ . '/handlers/token.php';
require __DIR__ . '/handlers/diag.php';
require __DIR__ . '/handlers/help.php';

set_exception_handler(function (Throwable $e): void {
    if ($e instanceof ApiError) {
        respond_err($e->errCode, $e->getMessage(), $e->httpStatus);
    }
    error_log('[pbxapi] ' . get_class($e) . ': ' . $e->getMessage() . ' @ ' . $e->getFile() . ':' . $e->getLine());
    respond_err('upstream_error', '服务内部错误', 502);
});

$routes = require __DIR__ . '/routes.php';

// ---- 启动自检：路由表必须和实现对得上，不一致直接报错，不带着假契约对外服务 ----
foreach ($routes as $r) {
    if (!function_exists($r['handler'] ?? '')) {
        error_log('[pbxapi] 路由 ' . ($r['path'] ?? '?') . ' 的 handler 不存在：' . ($r['handler'] ?? 'null'));
        respond_err('upstream_error', '接口配置异常', 502);
    }
    if (!in_array($r['scope'] ?? '', ['public', 'read', 'write', 'admin', 'diag', 'recording', 'auth'], true)) {
        error_log('[pbxapi] 路由 ' . ($r['path'] ?? '?') . ' 的 scope 非法');
        respond_err('upstream_error', '接口配置异常', 502);
    }
    if (strpos($r['path'] ?? '', '/api/v1/') !== 0) {
        error_log('[pbxapi] 路由路径未带版本前缀：' . ($r['path'] ?? '?'));
        respond_err('upstream_error', '接口配置异常', 502);
    }
}

// ---- 匹配 ----
$method = strtoupper($_SERVER['REQUEST_METHOD'] ?? 'GET');
// HEAD 按 GET 处理：探活/预检的客户端只回头，但路由必须认它，不能甩 405/404
if ($method === 'HEAD') {
    $method = 'GET';
}
$path   = parse_url($_SERVER['REQUEST_URI'] ?? '/', PHP_URL_PATH) ?: '/';
$path   = rtrim($path, '/');
if ($path === '') {
    $path = '/';
}

$matched = null;
$eargs   = [];

foreach ($routes as $r) {
    if ($r['method'] !== $method) {
        continue;
    }
    $rp = rtrim($r['path'], '/');
    $a  = explode('/', trim($rp, '/'));
    $b  = explode('/', trim($path, '/'));
    if (count($a) !== count($b)) {
        continue;
    }
    $args = [];
    $ok   = true;
    foreach ($a as $i => $seg) {
        if ($seg !== '' && $seg[0] === '{' && substr($seg, -1) === '}') {
            $args[substr($seg, 1, -1)] = rawurldecode($b[$i]);
            continue;
        }
        if ($seg !== $b[$i]) {
            $ok = false;
            break;
        }
    }
    if ($ok) {
        $matched = $r;
        $eargs   = $args;
        break;
    }
}

if ($matched === null) {
    throw new ApiError('not_found', '接口不存在', 404);
}

// ---- 认证 ----
if (($matched['scope'] ?? 'public') !== 'public') {
    auth_check($matched);
}

// ---- 分发 ----
$fn = $matched['handler'];
$fn($eargs);
