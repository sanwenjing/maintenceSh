<?php
/**
 * token 自身：状态查询与续期。
 *
 * rotate 用 read scope 即可：新 token 继承原 scope，
 * 所以只读的钥匙续出来的还是只读，不会凭空长出写权限。
 */
declare(strict_types=1);

function token_plain(): string
{
    return rtrim(strtr(base64_encode(random_bytes(32)), '+/', '-_'), '=');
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
                'scope 只能收窄，不能新增。当前令牌只有：' . implode(',', $scope),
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
