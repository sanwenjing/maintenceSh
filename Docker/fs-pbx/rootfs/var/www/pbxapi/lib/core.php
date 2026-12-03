<?php
/**
 * PBX API 核心：常量、配置、错误、响应、审计。
 *
 * 这一层不知道任何业务，只提供"怎么说话"。
 */
declare(strict_types=1);

const PBXAPI_VERSION = '1.0.0';
define('PBXAPI_ROOT', dirname(__DIR__));
define('PBXAPI_DATA', PBXAPI_ROOT . '/data');

class ApiError extends Exception
{
    public $errCode;
    public $httpStatus;

    public function __construct(string $code, string $msg, int $http = 400)
    {
        parent::__construct($msg);
        $this->errCode    = $code;
        $this->httpStatus = $http;
    }
}

/**
 * 运行时配置。php-fpm 不继承 docker -e，所以由 init 脚本把环境变量落成
 * data/config.json，这里只读文件。文件缺失时退回容器内固定默认值。
 */
function api_conf(): array
{
    static $c = null;
    if ($c !== null) {
        return $c;
    }
    if (!is_dir(PBXAPI_DATA)) {
        @mkdir(PBXAPI_DATA, 0750, true);
    }
    $c = [];
    $f = PBXAPI_DATA . '/config.json';
    if (is_file($f)) {
        $j = json_decode((string) file_get_contents($f), true);
        if (is_array($j)) {
            $c = $j;
        }
    }
    $c += [
        'db_host'      => '127.0.0.1',
        'db_name'      => 'fusionpbx',
        'db_user'      => 'fusionpbx',
        'db_pass'      => 'fpbx_local_only',
        'domain'       => '',
        'rate_per_min' => 120,
    ];
    return $c;
}

function json_out(array $payload, int $http = 200): void
{
    if (!headers_sent()) {
        http_response_code($http);
        header('Content-Type: application/json; charset=utf-8');
        header('Cache-Control: no-store');
        header('X-Content-Type-Options: nosniff');
    }
    echo json_encode($payload, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
    exit;
}

function respond_ok($data = []): void
{
    json_out(['ok' => true, 'data' => $data, 'ts' => time()]);
}

function respond_err(string $code, string $msg, int $http = 400): void
{
    json_out(['ok' => false, 'error' => ['code' => $code, 'message' => $msg], 'ts' => time()], $http);
}

/**
 * 审计。密码、token 一律在调用方就打码，不靠这里兜。
 */
function audit(string $action, array $detail = [], bool $ok = true): void
{
    if (!is_dir(PBXAPI_DATA)) {
        @mkdir(PBXAPI_DATA, 0750, true);
    }
    $line = json_encode([
        'ts'     => time(),
        // source 用来分辨"人进了容器"和"API 调用"——重置 token 只能来自 cli，这一条是审计的关键
        'source' => PHP_SAPI === 'cli' ? 'cli' : 'api',
        'ip'     => $_SERVER['REMOTE_ADDR'] ?? '',
        'token'  => $GLOBALS['__token_name'] ?? 'cli',
        'action' => $action,
        'ok'     => $ok,
        'detail' => $detail,
    ], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
    @file_put_contents(PBXAPI_DATA . '/audit.jsonl', $line . "\n", FILE_APPEND | LOCK_EX);
}

function body_json(): array
{
    $raw = file_get_contents('php://input');
    if ($raw === false || trim($raw) === '') {
        return [];
    }
    $d = json_decode($raw, true);
    if (!is_array($d)) {
        throw new ApiError('bad_request', '请求体不是合法 JSON');
    }
    return $d;
}

/** 从请求里取一个字符串参数，并校验长度 */
function req_str(array $src, string $key, int $max = 200, bool $required = true): string
{
    if (!isset($src[$key]) || !is_scalar($src[$key])) {
        if ($required) {
            throw new ApiError('bad_request', "缺少参数 $key");
        }
        return '';
    }
    $v = trim((string) $src[$key]);
    if ($required && $v === '') {
        throw new ApiError('bad_request', "参数 $key 不能为空");
    }
    if (mb_strlen($v) > $max) {
        throw new ApiError('bad_request', "参数 $key 过长（上限 $max）");
    }
    return $v;
}

function req_int(array $src, string $key, int $default = 0): int
{
    return isset($src[$key]) && is_numeric($src[$key]) ? (int) $src[$key] : $default;
}
