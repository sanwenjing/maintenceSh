<?php
/**
 * token 自身：状态查询、续期、签发、吊销、清单。
 *
 * rotate 用 read scope 即可：新 token 继承原 scope，只能收窄不能变宽。
 * 要换一套权限（含新增档位）走 issue，那是 admin 档的动作，单独审计。
 *
 * 为什么把 issue 和 rotate 分开：旋转是"同一把钥匙换新的"，签发是
 * "给另一个接入方开一把"。塞进同一个接口，审计里会出现"续期顺手涨了
 * 权限"这种说不清的事故，出问题查不出是谁签的。
 */
declare(strict_types=1);

/** 可签发的档位。改这里要同步 bin/pbxapi 的 usage 与 index.php 的自检白名单。 */
const TOK_ISSUE_SCOPES = ['read', 'write', 'diag', 'recording', 'admin'];

/** 同时在用的令牌上限：防脚本刷，也防令牌表无上限膨胀 */
const TOK_MAX_ACTIVE = 20;

/** 临时令牌的有效期上限（天）。短牌就该短，长牌走 issue。 */
const TOK_TEMP_MAX_DAYS = 30;

function token_plain(): string
{
    return rtrim(strtr(base64_encode(random_bytes(32)), '+/', '-_'), '=');
}

function tok_is_admin(array $t): bool
{
    return in_array('admin', (array) ($t['scope'] ?? []), true);
}

/** 这把令牌自己最多能触到哪些挡位。admin 视为全白名单。 */
function tok_allowed_scopes(array $t): array
{
    if (tok_is_admin($t)) {
        return TOK_ISSUE_SCOPES;
    }
    return array_values(array_intersect((array) ($t['scope'] ?? []), TOK_ISSUE_SCOPES));
}

/** 解析请求里的 scope：支持数组或逗号串，逐项校验白名单 */
function tok_parse_scope($raw): array
{
    if (is_string($raw)) {
        $raw = explode(',', $raw);
    }
    if (!is_array($raw) || !$raw) {
        throw new ApiError('bad_request', 'scope 必须是非空数组，例如 ["recording"]', 400);
    }
    $out = [];
    foreach ($raw as $s) {
        if (!is_scalar($s)) {
            throw new ApiError('bad_request', 'scope 元素必须是字符串', 400);
        }
        $s = strtolower(trim((string) $s));
        if ($s === '') {
            continue;
        }
        if (!in_array($s, TOK_ISSUE_SCOPES, true)) {
            throw new ApiError('bad_request', 'scope 非法：' . $s . '（只能是 ' . implode(' / ', TOK_ISSUE_SCOPES) . '）', 400);
        }
        $out[] = $s;
    }
    $out = array_values(array_unique($out));
    if (!$out) {
        throw new ApiError('bad_request', 'scope 必须是非空数组', 400);
    }
    return $out;
}

function tok_status(array $args): void
{
    $t = $GLOBALS['__token'];
    respond_ok([
        'name'         => $t['name'] ?? '',
        'scope'        => $t['scope'] ?? [],
        'created'      => (int) ($t['created'] ?? 0),
        'expires'      => (int) ($t['expires'] ?? 0),
        'grace_until'  => (int) ($t['grace_until'] ?? 0),
        'days_left'    => token_days_left($t),
        'needs_rotate' => token_needs_rotate($t),
        'status'       => $t['status'] ?? '',
    ]);
}

function tok_rotate(array $args): void
{
    $cur   = $GLOBALS['__token'];
    $now   = time();
    $plain = token_plain();
    $hash  = hash('sha256', $plain);
    $ttl   = 90 * 86400;

    $newId = 't_' . substr(bin2hex(random_bytes(4)), 0, 8);

    // scope 只许收窄、不许新增：能自加档的续期接口等于没有权限隔离
    $scope = $cur['scope'] ?? ['read'];
    $reqScope = strtolower(trim((string) ($_GET['scope'] ?? '')));
    if ($reqScope !== '') {
        $want = array_values(array_unique(array_filter(array_map('trim', explode(',', $reqScope)))));
        $bad  = array_diff($want, $scope);
        if (!$want) {
            throw new ApiError('bad_request', 'scope 不能为空', 400);
        }
        if ($bad) {
            throw new ApiError(
                'bad_request',
                'scope 只能收窄，不能新增。要换档位请用 POST /api/v1/token/issue（需 admin 档）。当前令牌只有：' . implode(',', $scope),
                400
            );
        }
        $scope = $want;
    }

    $new = [
        'id'          => $newId,
        'name'        => $cur['name'] ?? 'default',
        'hash'        => $hash,
        'scope'       => $scope,
        'created'     => $now,
        'expires'     => $now + $ttl,
        'grace_until' => 0,
        'last_used'   => 0,
        'last_ip'     => '',
        'status'      => 'active',
    ];

    with_token_lock(function (array &$d) use ($cur, $new, $now) {
        foreach ($d['tokens'] as &$t) {
            // 同一 name 下还有别的 active 钥匙（上次 rotate 发出去但没存住的），直接作废
            if (($t['name'] ?? '') === ($cur['name'] ?? '') && ($t['id'] ?? '') !== ($cur['id'] ?? '')
                && ($t['status'] ?? '') === 'active') {
                $t['status'] = 'revoked';
            }
            // 当前这把进入宽限期：7 天后强制失效，不再可续
            if (($t['id'] ?? '') === ($cur['id'] ?? '')) {
                if (($t['status'] ?? '') === 'active') {
                    $t['status']      = 'grace';
                    $t['grace_until'] = $now + 7 * 86400;
                }
            }
        }
        unset($t);
        $d['tokens'][] = $new;
    });

    audit('续期 token', ['name' => $new['name'], 'new_id' => $new['id'], 'token' => '***']);

    respond_ok([
        'token'       => $plain,
        'id'          => $newId,
        'scope'       => $scope,
        'expires'     => $new['expires'],
        'grace_until' => $now + 7 * 86400,
    ]);
}

/**
 * 签发一把新令牌。
 *
 * 这是 admin 档动作：能改配置的钥匙本来就能改令牌库，所以这里不新增提权面，
 * 只是把"人进容器敲命令 + 人工传明文"换成"有审计的接口调用"。
 * 明文只在本次响应里出现，之后查不到也取不回。
 */
function tok_issue(array $args): void
{
    $cur = $GLOBALS['__token'];
    $now = time();
    $b   = body_json();

    $name = req_str($b, 'name', 32);
    if (!preg_match('/^[A-Za-z0-9_.\-]{2,32}$/', $name)) {
        throw new ApiError('bad_request', 'name 只能用字母、数字、下划线、点、横线，长度 2-32', 400);
    }

    $scope = tok_parse_scope($b['scope'] ?? null);

    $ttl = isset($b['ttl_days']) && is_numeric($b['ttl_days']) ? (int) $b['ttl_days'] : 90;
    if ($ttl < 1 || $ttl > 365) {
        throw new ApiError('bad_request', 'ttl_days 范围 1-365', 400);
    }

    $plain = token_plain();
    $id    = 't_' . substr(bin2hex(random_bytes(4)), 0, 8);

    $new = [
        'id'          => $id,
        'name'        => $name,
        'hash'        => hash('sha256', $plain),
        'scope'       => $scope,
        'created'     => $now,
        'expires'     => $now + $ttl * 86400,
        'grace_until' => 0,
        'last_used'   => 0,
        'last_ip'     => '',
        'status'      => 'active',
    ];

    with_token_lock(function (array &$d) use ($new) {
        $active = 0;
        foreach ($d['tokens'] as $t) {
            if (($t['status'] ?? '') === 'active' && token_alive($t)) {
                $active++;
                if (($t['name'] ?? '') === $new['name']) {
                    // 同名两把活着，出事时说不清是谁签的、该撤哪一把
                    throw new ApiError(
                        'name_in_use',
                        '已存在同名且有效的令牌：' . $new['name'] . '。先 POST /api/v1/token/revoke 撤掉它，或换个 name。',
                        409
                    );
                }
            }
        }
        if ($active >= TOK_MAX_ACTIVE) {
            throw new ApiError(
                'too_many_tokens',
                '有效令牌已达上限 ' . TOK_MAX_ACTIVE . ' 把，先撤掉不用的再签。',
                409
            );
        }
        $d['tokens'][] = $new;
    });

    audit('API 签发 token', [
        'issuer'   => ($cur['name'] ?? '') . '/' . ($cur['id'] ?? ''),
        'new'      => $new['name'],
        'new_id'   => $new['id'],
        'scope'    => $scope,
        'ttl_days' => $ttl,
        'token'    => '***',
    ]);

    respond_ok([
        'token'     => $plain,
        'id'        => $id,
        'name'      => $name,
        'scope'     => $scope,
        'created'   => $now,
        'expires'   => $new['expires'],
        'ttl_days'  => $ttl,
        'notice'    => '明文只在本响应中出现这一次，之后任何接口都不再返回，请立即落库。',
    ]);
}

/**
 * 签发临时令牌（任何有效令牌都能调）。
 *
 * 通用的短牌通道：不要求 admin，也不为某个业务做专用端点。
 * 安全只靠一条规则——**新令牌的挡位必须是调用者自身挡位的子集**。
 * 所以 read 令牌签不出 recording，谁都签不出 admin；而哪天新增了 logs
 * 这类挡位，有 logs 的令牌自己就能签 logs，不用改这里一行代码。
 *
 * 另一条：有效期不超过调用者自己剩余的天数，且临时牌上限 30 天。
 * 否则一把明天到期的牌能签出一年期的，等于绕开有效期。
 */
function tok_temp(array $args): void
{
    $cur = $GLOBALS['__token'];
    $now = time();
    $b   = body_json();

    $allowed = tok_allowed_scopes($cur);
    if (!$allowed) {
        throw new ApiError('forbidden', '当前令牌没有任何可签发的挡位', 403);
    }

    $want = tok_parse_scope($b['scope'] ?? null);
    $bad  = array_values(array_diff($want, $allowed));
    if ($bad) {
        throw new ApiError(
            'forbidden',
            '不能签发超出自身挡位的令牌：' . implode(',', $bad)
            . '。当前令牌只能签：' . implode(',', $allowed),
            403
        );
    }

    $leftDays = max(1, (int) ceil(token_days_left($cur)));
    $capDays  = min(TOK_TEMP_MAX_DAYS, $leftDays);

    $req = isset($b['ttl_days']) && is_numeric($b['ttl_days']) ? (int) $b['ttl_days'] : 1;
    if ($req < 1) {
        throw new ApiError('bad_request', 'ttl_days 至少 1 天', 400);
    }
    if ($req > $capDays) {
        throw new ApiError(
            'ttl_too_long',
            'ttl_days 超过上限：本令牌最多能签 ' . $capDays . ' 天（临时牌上限 '
            . TOK_TEMP_MAX_DAYS . ' 天，且不超过自身剩余 ' . $leftDays . ' 天）',
            400
        );
    }

    $label = '';
    if (isset($b['label']) && is_scalar($b['label'])) {
        $label = mb_substr(trim((string) $b['label']), 0, 40);
    }

    $name  = 'tmp-' . date('Ymd-Hi', $now) . '-' . substr(bin2hex(random_bytes(2)), 0, 4);
    $plain = token_plain();
    $id    = 't_' . substr(bin2hex(random_bytes(4)), 0, 8);

    $new = [
        'id'          => $id,
        'name'        => $name,
        'hash'        => hash('sha256', $plain),
        'scope'       => $want,
        'created'     => $now,
        'expires'     => $now + $req * 86400,
        'grace_until' => 0,   // 临时牌不给宽限期，到点就死
        'last_used'   => 0,
        'last_ip'     => '',
        'status'      => 'active',
        'kind'        => 'temp',
        'issued_by'   => (string) ($cur['id'] ?? ''),
        'label'       => $label,
    ];

    with_token_lock(function (array &$d) use ($new) {
        $active = 0;
        foreach ($d['tokens'] as $t) {
            if (($t['status'] ?? '') === 'active' && token_alive($t)) {
                $active++;
            }
        }
        if ($active >= TOK_MAX_ACTIVE) {
            throw new ApiError(
                'too_many_tokens',
                '有效令牌已达上限 ' . TOK_MAX_ACTIVE . ' 把，等临时牌过期或先撤掉不用的。',
                409
            );
        }
        $d['tokens'][] = $new;
    });

    audit('API 签发临时 token', [
        'issuer'   => ($cur['name'] ?? '') . '/' . ($cur['id'] ?? ''),
        'new'      => $new['name'],
        'new_id'   => $new['id'],
        'scope'    => $want,
        'ttl_days' => $req,
        'label'    => $label,
        'token'    => '***',
    ]);

    respond_ok([
        'token'     => $plain,
        'id'        => $id,
        'name'      => $name,
        'scope'     => $want,
        'label'     => $label,
        'issued_by' => $new['issued_by'],
        'created'   => $now,
        'expires'   => $new['expires'],
        'ttl_days'  => $req,
        'notice'    => '明文只在本响应中出现这一次；到期自动失效，脚本会把过期记录清掉。',
    ]);
}

/**
 * 吊销：admin 撤任何人；非 admin 只能撤自己签出去的（issued_by 是自己）。
 * 立即生效。
 */
function tok_revoke(array $args): void
{
    $cur = $GLOBALS['__token'];
    $b   = body_json();
    $id  = isset($b['id']) && is_scalar($b['id']) ? trim((string) $b['id']) : '';
    $nm  = isset($b['name']) && is_scalar($b['name']) ? trim((string) $b['name']) : '';
    if ($id === '' && $nm === '') {
        throw new ApiError('bad_request', '需要 id 或 name 之一', 400);
    }
    if ($id !== '' && $id === ($cur['id'] ?? '')) {
        throw new ApiError('bad_request', '不能吊销自己正在用的这把；换一把 admin 令牌来撤，或在本机执行 pbxapi token revoke', 400);
    }
    if ($id === '' && $nm === ($cur['name'] ?? '') && ($cur['name'] ?? '') !== '') {
        // 按 name 撤时，如果这个名字就是调用者自己，等于把自己锁在门外
        throw new ApiError('bad_request', '不能吊销自己正在用的这把（name 相同）；换一把 admin 令牌来撤，或在本机执行 pbxapi token revoke', 400);
    }

    $isAdmin = tok_is_admin($cur);
    $done    = [];
    $denied  = false;
    with_token_lock(function (array &$d) use ($id, $nm, $cur, $isAdmin, &$done, &$denied) {
        foreach ($d['tokens'] as &$t) {
            if (($t['status'] ?? '') === 'revoked') {
                continue;
            }
            $hit = ($id !== '' && ($t['id'] ?? '') === $id)
                || ($id === '' && ($t['name'] ?? '') === $nm);
            if (!$hit) {
                continue;
            }
            if (($t['id'] ?? '') === ($cur['id'] ?? '')) {
                continue; // 自己不动，前面已拦，这里兜一道
            }
            // 非 admin 只能撤自己签出去的
            if (!$isAdmin && (string) ($t['issued_by'] ?? '') !== (string) ($cur['id'] ?? '')) {
                $denied = true;
                continue;
            }
            $t['status'] = 'revoked';
            $done[] = ['id' => $t['id'], 'name' => $t['name'], 'scope' => (array) ($t['scope'] ?? [])];
        }
        unset($t);
    });

    audit('API 吊销 token', [
        'issuer'  => ($cur['name'] ?? '') . '/' . ($cur['id'] ?? ''),
        'by'      => $id !== '' ? 'id:' . $id : 'name:' . $nm,
        'revoked' => $done,
        'denied'  => $denied,
    ]);

    if (!$done && $denied) {
        throw new ApiError('forbidden', '这把不是你签出去的，只有 admin 能撤别人的令牌', 403);
    }
    if (!$done) {
        throw new ApiError('not_found', '没找到匹配的有效令牌', 404);
    }
    respond_ok(['revoked' => $done, 'count' => count($done)]);
}

/**
 * 清单：只给元数据，永不回明文与 hash。
 * admin 看全部；非 admin 只看自己签出去的短牌（好让他们自己管自己发的）。
 */
function tok_list(array $args): void
{
    $cur     = $GLOBALS['__token'];
    $isAdmin = tok_is_admin($cur);
    $items   = [];
    foreach (tokens_load()['tokens'] as $t) {
        if (($t['status'] ?? '') === 'revoked') {
            continue;
        }
        if (!$isAdmin && (string) ($t['issued_by'] ?? '') !== (string) ($cur['id'] ?? '')) {
            continue;
        }
        $items[] = [
            'id'         => $t['id'] ?? '',
            'name'       => $t['name'] ?? '',
            'scope'      => (array) ($t['scope'] ?? []),
            'status'     => $t['status'] ?? '',
            'kind'       => (string) ($t['kind'] ?? 'long'),
            'label'      => (string) ($t['label'] ?? ''),
            'issued_by'  => (string) ($t['issued_by'] ?? ''),
            'created'    => (int) ($t['created'] ?? 0),
            'expires'    => (int) ($t['expires'] ?? 0),
            'grace_until' => (int) ($t['grace_until'] ?? 0),
            'days_left'  => token_days_left($t),
            'last_used'  => (int) ($t['last_used'] ?? 0),
            'last_ip'    => (string) ($t['last_ip'] ?? ''),
        ];
    }
    respond_ok([
        'items' => $items,
        'total' => count($items),
        'cap'   => TOK_MAX_ACTIVE,
        'scope' => $isAdmin ? 'all' : 'own',
    ]);
}
