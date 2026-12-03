<?php
/**
 * 数据库：只提供连接和"当前域"，不封装业务。
 */
declare(strict_types=1);

function db(): PDO
{
    static $pdo = null;
    if ($pdo instanceof PDO) {
        return $pdo;
    }
    $c = api_conf();
    try {
        $pdo = new PDO(
            "pgsql:host={$c['db_host']};dbname={$c['db_name']}",
            $c['db_user'],
            $c['db_pass'],
            [
                PDO::ATTR_ERRMODE            => PDO::ERRMODE_EXCEPTION,
                PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC,
                PDO::ATTR_EMULATE_PREPARES   => false,
            ]
        );
    } catch (Throwable $e) {
        error_log('[pbxapi] db connect: ' . $e->getMessage());
        throw new ApiError('upstream_error', '数据库连接失败', 502);
    }
    return $pdo;
}

/** 单域环境下的当前域 UUID */
function domain_uuid(): string
{
    static $u = null;
    if ($u !== null) {
        return $u;
    }
    $c = api_conf();
    if (!empty($c['domain'])) {
        $st = db()->prepare("SELECT domain_uuid FROM v_domains WHERE domain_name = ? LIMIT 1");
        $st->execute([$c['domain']]);
    } else {
        $st = db()->query("SELECT domain_uuid FROM v_domains WHERE domain_enabled = 'true' ORDER BY domain_name LIMIT 1");
    }
    $u = (string) ($st->fetchColumn() ?: '');
    if ($u === '') {
        throw new ApiError('upstream_error', '没有可用的域', 502);
    }
    return $u;
}

function domain_name(): string
{
    static $n = null;
    if ($n !== null) {
        return $n;
    }
    $c = api_conf();
    if (!empty($c['domain'])) {
        return $n = (string) $c['domain'];
    }
    $st = db()->query("SELECT domain_name FROM v_domains WHERE domain_enabled = 'true' ORDER BY domain_name LIMIT 1");
    $n = (string) ($st->fetchColumn() ?: '');
    return $n;
}

/** pgsql 布尔字段可能是 bool / 't' / 'true' / '1' */
function pg_true($v): bool
{
    return in_array($v, [true, 1, '1', 't', 'true', 'TRUE'], true);
}
