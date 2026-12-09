<?php
/**
 * PBX API 核心：常量、配置、错误、响应、审计。
 *
 * 这一层不知道任何业务，只提供"怎么说话"。
 */
declare(strict_types=1);

const PBXAPI_VERSION = '2.4.0';
define('PBXAPI_ROOT', dirname(__DIR__));
define('PBXAPI_DATA', PBXAPI_ROOT . '/data');

/**
 * 构建信息：从 /etc/pbx-build.json 读，不从源码读常量。
 *
 * 为什么不 sed 源码：镜像是发布物，镜像里的代码要能和仓库一一对上；
 * 版本是构建期事实，放 /etc 才不影响「镜像里的代码 == 仓库里的代码」。
 * 文件缺失时回退 dev，本地直接跑源码也不会炸。
 */
function pbx_build(): array
{
    static $cache = null;
    if ($cache !== null) {
        return $cache;
    }
    $f   = '/etc/pbx-build.json';
    $arr = is_readable($f) ? json_decode((string) @file_get_contents($f), true) : null;
    if (!is_array($arr)) {
        $arr = [];
    }
    // 键名就是对外字段名，读什么就给什么，中间不再换名。
    $cache = [
        'api_version'        => (string) ($arr['api_version']        ?? PBXAPI_VERSION),
        'image_version'      => (string) ($arr['image_version']      ?? 'dev'),
        'image_commit'       => (string) ($arr['image_commit']       ?? 'unknown'),
        'image_built_at'     => (string) ($arr['image_built_at']     ?? 'unknown'),
        'freeswitch_version' => (string) ($arr['freeswitch_version'] ?? 'unknown'),
        'fusionpbx_version'  => (string) ($arr['fusionpbx_version']  ?? 'unknown'),
    ];
    return $cache;
}

/**
 * 取单个构建字段，缺失时给 'unknown'，不返回 null。
 *
 * 为什么不直接 pbx_build()['x']：PHP 8 取不存在的键只留 warning、给 null，
 * 接口照常回 200 —— 改键名时漏改一处就静默空掉，而且不一定有人发现。
 * 0.67 就在 /status 和 help 上各空过一次。这里把「缺失」显式化，键名也收在一处。
 */
function pbx_version(string $key): string
{
    $b = pbx_build();
    return (isset($b[$key]) && $b[$key] !== '') ? (string) $b[$key] : 'unknown';
}

/**
 * 运行态自述：容器有没有 NET_ADMIN、走的是不是 host 网络。
 *
 * 加这个是因为踩过：镜像里有 iptables、封禁代码也写对了，但容器是手工
 * 起的，既没 cap 也不是 host 网络，封禁静默失效。让接口自己说话，
 * 比事后登机器 docker inspect 强。
 *
 * 网络模式是启发式：默认路由网关落在 docker 默认 bridge 网段 172.17.0.0/16
 * 就认为不是 host；判不准报 unknown，不硬猜。
 */
function pbx_runtime(): array
{
    // CapEff 必须看 PID 1：php-fpm 以 nginx 用户跑，CapEff 被清空，
    // 读 /proc/self 永远得 0，会误报「没有 NET_ADMIN」。
    $cap = 0;
    foreach (['/proc/1/status', '/proc/self/status'] as $f) {
        $st = @file_get_contents($f);
        if ($st !== false && preg_match('/^CapEff:\s*([0-9a-fA-F]+)/m', $st, $m)) {
            $cap = hexdec($m[1]);
            if ($cap > 0) {
                break;
            }
        }
    }
    $netAdmin = ($cap & (1 << 12)) !== 0;   // CAP_NET_ADMIN = 12

    // 光有 cap 不算数，iptables 真跑得起来才算能封。只读探测，不动规则。
    // rc=0 链在；rc=1 链不在但 iptables 可用；其余（含 exec 被禁）视为不可用。
    $canBan = false;
    if ($netAdmin) {
        $out = [];
        $rc  = 255;
        @exec('iptables -S AIP_BLOCK >/dev/null 2>&1', $out, $rc);
        $canBan = ($rc === 0 || $rc === 1);
    }

    // 网络模式：host 模式下容器与宿主共享 netns，能看到宿主上所有网卡
    // （尤其 docker0）；bridge 模式只有 eth0/lo。
    $net  = 'unknown';
    $ifs  = @scandir('/sys/class/net') ?: [];
    $gw   = '';
    $rt   = @file_get_contents('/proc/net/route');
    if ($rt !== false) {
        foreach (explode("\n", $rt) as $line) {
            $c = preg_split('/\s+/', trim($line));
            if (count($c) >= 4 && $c[1] === '00000000' && $c[2] !== '00000000') {
                $oct = array_reverse(str_split($c[2], 2));
                $gw  = long2ip(hexdec(implode('', $oct)));
                break;
            }
        }
    }
    if (in_array('docker0', $ifs, true)) {
        $net = 'host';
    } elseif (preg_match('/^172\.(1[6-9]|2[0-9]|3[01])\./', $gw)) {
        $net = 'bridge';
    }

    return [
        'net'       => $net,
        'net_admin' => $netAdmin,
        'can_ban'   => $canBan,
        'cap_eff'   => sprintf('%x', $cap),
    ];
}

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

/**
 * 调用方地址：主控端在被控端眼里是哪个 IP。
 *
 * 只认 TCP 直连的对端地址。被控端是直连暴露的，前面没有代理，
 * 所以任何 X-Forwarded-For 都只可能是伪造——认它等于让人随手
 * 把别人的地址写成自己的。
 *
 * 这个值不是给本机判断用的。主控端拿它去算封禁策略，避免策略
 * 把下发通道自己封掉。被控端只负责如实交出观测到的事实。
 */
function caller_ip(): string
{
    if (PHP_SAPI === 'cli') {
        return 'cli';
    }
    return $_SERVER['REMOTE_ADDR'] ?? '';
}

function json_out(array $payload, int $http = 200): void
{
    $payload['caller_ip'] = caller_ip();

    $body = json_encode($payload, JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
    if ($body === false) {
        $body = '{"ok":false,"error":{"code":"encode_failed","message":"响应序列化失败"}}';
        $http = 500;
    }

    if (!headers_sent()) {
        http_response_code($http);
        header('Content-Type: application/json; charset=utf-8');
        header('Cache-Control: no-store');
        header('X-Content-Type-Options: nosniff');
        // 显式给长度，不走 chunked：有的客户端/中间代理把 chunked 读成 0 字节 body
        header('Content-Length: ' . strlen($body));
    }

    // HEAD 只回头不回体
    if (strtoupper($_SERVER['REQUEST_METHOD'] ?? 'GET') !== 'HEAD') {
        echo $body;
    }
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
        'ip'     => caller_ip(),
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
