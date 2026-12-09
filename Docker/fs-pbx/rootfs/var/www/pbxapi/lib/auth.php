<?php
/**
 * 认证：token 表、限流、scope 校验。
 *
 * 服务端只存 sha256，明文只在生成那一刻出现一次。
 * token 不是"一个字符串"，是一张钥匙表：每个接入方一把，可单独吊销。
 */
declare(strict_types=1);

function tokens_path(): string
{
    return PBXAPI_DATA . '/tokens.json';
}

function tokens_load(): array
{
    $f = tokens_path();
    if (!is_file($f)) {
        return ['tokens' => []];
    }
    $fp = @fopen($f, 'r');
    if (!$fp) {
        return ['tokens' => []];
    }
    flock($fp, LOCK_SH);
    $raw = stream_get_contents($fp);
    flock($fp, LOCK_UN);
    fclose($fp);

    $d = json_decode((string) $raw, true);
    if (!is_array($d) || !isset($d['tokens']) || !is_array($d['tokens'])) {
        return ['tokens' => []];
    }
    return $d;
}

/**
 * 写回。用临时文件 + rename，避免读到半截文件。
 * 调用方需在 read-modify-write 时自己持有 tokens.lock（见 with_token_lock）。
 */
function tokens_save(array $d): void
{
    $f   = tokens_path();
    $tmp = $f . '.tmp.' . getmypid();
    $fp  = @fopen($tmp, 'w');
    if (!$fp) {
        throw new ApiError('upstream_error', '无法写入 token 文件', 502);
    }
    fwrite($fp, json_encode($d, JSON_PRETTY_PRINT | JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES));
    fflush($fp);
    fclose($fp);
    @chmod($tmp, 0600);
    if (!@rename($tmp, $f)) {
        @unlink($tmp);
        throw new ApiError('upstream_error', '无法写入 token 文件', 502);
    }
}

/** 在独占锁下执行 read-modify-save */
function with_token_lock(callable $fn)
{
    $lock = @fopen(PBXAPI_DATA . '/tokens.lock', 'c');
    if ($lock) {
        flock($lock, LOCK_EX);
    }
    try {
        $d = tokens_load();
        $r = $fn($d);
        tokens_save($d);
        return $r;
    } finally {
        if ($lock) {
            flock($lock, LOCK_UN);
            fclose($lock);
        }
    }
}

function token_find(string $plain): ?array
{
    $h = hash('sha256', $plain);
    foreach (tokens_load()['tokens'] as $t) {
        if (isset($t['hash']) && hash_equals((string) $t['hash'], $h)) {
            return $t;
        }
    }
    return null;
}

/** 一把 token 是否仍在有效期内（含宽限期） */
function token_alive(array $t): bool
{
    $dead = max((int) ($t['expires'] ?? 0), (int) ($t['grace_until'] ?? 0));
    return time() < $dead;
}

/**
 * 剩余天数按 PBX 时钟算，不依赖 Host。
 * 进入续期窗口的条件：已过 45 天 且 仍是 active。
 */
function token_days_left(array $t): int
{
    $dead = max((int) ($t['expires'] ?? 0), (int) ($t['grace_until'] ?? 0));
    return (int) floor(($dead - time()) / 86400);
}

function token_needs_rotate(array $t): bool
{
    if (($t['status'] ?? '') !== 'active') {
        return false;
    }
    $created = (int) ($t['created'] ?? 0);
    $life    = (int) ($t['expires'] ?? 0) - $created;
    if ($life <= 0) {
        return true;
    }
    return (time() - $created) >= (int) ($life / 2);
}

function token_touch(array $t): void
{
    $now = time();
    if ($now - (int) ($t['last_used'] ?? 0) < 60) {
        return; // 一分钟内不重复写盘
    }
    with_token_lock(function (array &$d) use ($t, $now) {
        foreach ($d['tokens'] as &$x) {
            if ($x['id'] === $t['id']) {
                $x['last_used'] = $now;
                $x['last_ip']   = $_SERVER['REMOTE_ADDR'] ?? '';
                break;
            }
        }
        unset($x);
    });
}

/**
 * 限流：单 token 每分钟 N 次。用独立文件，不和 tokens.json 抢锁。
 */
function rate_check(string $tokenId): void
{
    $limit = (int) api_conf()['rate_per_min'];
    if ($limit <= 0) {
        return;
    }
    $f  = PBXAPI_DATA . '/rl.json';
    $fp = @fopen($f, 'c+');
    if (!$fp) {
        return; // 限流文件写不了不阻断业务
    }
    flock($fp, LOCK_EX);
    $raw = stream_get_contents($fp);
    $d   = $raw ? (json_decode($raw, true) ?: []) : [];
    $now = time();

    $win = $d[$tokenId] ?? ['t' => $now, 'c' => 0];
    if ($now - (int) $win['t'] >= 60) {
        $win = ['t' => $now, 'c' => 0];
    }
    $win['c'] = (int) $win['c'] + 1;
    $d[$tokenId] = $win;

    foreach ($d as $k => $v) {
        if ($now - (int) ($v['t'] ?? 0) > 300) {
            unset($d[$k]);
        }
    }

    ftruncate($fp, 0);
    rewind($fp);
    fwrite($fp, json_encode($d));
    fflush($fp);
    flock($fp, LOCK_UN);
    fclose($fp);

    if ($win['c'] > $limit) {
        throw new ApiError('rate_limited', '请求过于频繁', 429);
    }
}

/**
 * 校验请求，返回 token 记录。失败抛 ApiError。
 */
function auth_check(array $route): array
{
    $hdr = $_SERVER['HTTP_AUTHORIZATION'] ?? ($_SERVER['REDIRECT_HTTP_AUTHORIZATION'] ?? '');
    if (!preg_match('/^Bearer\s+(\S+)$/i', $hdr, $m)) {
        throw new ApiError('auth_failed', '缺少 Authorization: Bearer <token>', 401);
    }

    $t = token_find($m[1]);
    if (!$t) {
        throw new ApiError('auth_failed', 'token 无效', 401);
    }
    if (($t['status'] ?? '') === 'revoked') {
        throw new ApiError('auth_failed', 'token 已吊销', 401);
    }
    if (!token_alive($t)) {
        throw new ApiError('auth_failed', 'token 已过期，请在本机执行 pbxapi token new 重置', 401);
    }

    $need = $route['scope'] ?? 'read';
    $have = (array) ($t['scope'] ?? []);
    // 'auth' = 只要求是一把有效令牌，不看挡位。
    // 用在"令牌管理"这类接口上：谁能给自己发短牌，由 handler 按挡位包含关系判，不靠路由。
    if ($need !== 'auth' && !in_array($need, $have, true)) {
        throw new ApiError('forbidden', "scope 不足：该操作需要 $need", 403);
    }

    $GLOBALS['__token']      = $t;
    $GLOBALS['__token_name'] = $t['name'] ?? '';

    rate_check($t['id']);
    token_touch($t);

    return $t;
}
