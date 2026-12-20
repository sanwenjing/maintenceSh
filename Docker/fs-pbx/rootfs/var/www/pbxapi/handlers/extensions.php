<?php
/**
 * 分机：列表、详情、增、改、删、改密码、启停。
 *
 * 这里是"语义化"的边界：Host 只说"我要一个分机"，
 * 分机本体 + 语音信箱 + 配置重建全在这里事务性完成。
 * Host 永远不需要知道 v_devices / v_voicemails 存在。
 */
declare(strict_types=1);

function ext_arg(array $args): string
{
    $ext = (string) ($args['ext'] ?? '');
    if (!preg_match('/^\d{3,6}$/', $ext)) {
        throw new ApiError('bad_request', '分机号必须是 3-6 位数字');
    }
    return $ext;
}

/**
 * 当前注册表。fs_cli 有几十毫秒开销，缓存 5 秒。
 * 返回 [reg_user => 记录]，注册状态判断只依赖它。
 */
function reg_map(bool $fresh = false): array
{
    $cache = PBXAPI_DATA . '/regcache.json';
    if (!$fresh && is_file($cache) && (time() - filemtime($cache)) < 5) {
        $d = json_decode((string) file_get_contents($cache), true);
        if (is_array($d)) {
            return $d;
        }
    }

    $r     = fs_cli('show registrations', 5);
    $items = [];
    if ($r['ok'] && trim($r['out']) !== '') {
        $lines = preg_split('/\r?\n/', trim($r['out']));
        array_shift($lines); // 表头
        foreach ($lines as $ln) {
            if (trim($ln) === '') {
                continue;
            }
            $c = str_getcsv($ln);
            if (count($c) < 7) {
                continue;
            }
            $items[$c[0]] = [
                'user'    => $c[0],
                'realm'   => $c[1],
                'contact' => $c[3],
                'expires' => (int) $c[4],
                'ip'      => $c[5],
                'port'    => (int) $c[6],
                'proto'   => $c[7] ?? '',
            ];
        }
    }

    @file_put_contents($cache, json_encode($items));
    return $items;
}

function ext_ensure(string $ext): array
{
    $st = db()->prepare("SELECT * FROM v_extensions WHERE extension = ? AND domain_uuid = ? LIMIT 1");
    $st->execute([$ext, domain_uuid()]);
    $row = $st->fetch();
    if (!$row) {
        throw new ApiError('not_found', "分机 $ext 不存在", 404);
    }
    return $row;
}

/**
 * 每个分机允许几台终端同时在线。
 * 库里是 text，空值（NULL / ''）= 没填，实际按镜像 profile 的
 * max-registrations-per-extension（1）走。对外统一口径：
 * 数字 = 面板上显示的值；null = 没填。
 *
 * 注意：这台 FusionPBX 5.6.5 的 directory.lua 不会把分机的 max_registrations
 * 写进目录 XML（实测：改成 2 仍然第二台 403），所以有效上限只有 profile 那一个
 * 值。这个字段现在只是"显示成 1、跟实际一致"，不能真正放开多终端。
 */
function ext_maxreg($v): ?int
{
    $s = trim((string) $v);
    // 镜像里的 PHP 没编 ctype，用 preg 判数字
    return ($s === '' || !preg_match('/^\d+$/', $s)) ? null : (int) $s;
}

/**
 * 唯一的并发注册上限（profile 参数），从实际生效的 XML 读。
 */
function ext_reg_ceiling(): ?int
{
    $px = '/etc/freeswitch/sip_profiles/internal.xml';
    if (!is_readable($px)) {
        return null;
    }
    if (preg_match('#name="max-registrations-per-extension"\s+value="(\d+)"#', (string) file_get_contents($px), $m)) {
        return (int) $m[1];
    }
    return null;
}

/**
 * 分机侧只有一个值能和 profile 一致：1。传别的直接拒绝，
 * 别让人以为"填 3 就能开三台"—— 实测填了也不生效。
 */
function ext_check_maxreg($v): void
{
    $m = (int) $v;
    $cap = ext_reg_ceiling();
    if ($m < 1 || ($cap !== null && $m > $cap)) {
        throw new ApiError('bad_request',
            '这台 PBX 的并发注册上限由镜像统一固定为 ' . ($cap ?? 1)
            . ' 台/分机，不支持按分机放宽（填了也不生效）。要改必须改镜像 profile 参数。');
    }
}

/**
 * 在线注册列表。
 * 与 ext_index 的区别：这里不查库，只回 FS 的实时注册表，给监控用。
 */
function reg_index(array $args): void
{
    $reg   = reg_map(true);
    $items = [];
    foreach ($reg as $r) {
        $items[] = [
            'user'    => $r['user'],
            'ip'      => $r['ip'],
            'port'    => $r['port'],
            'proto'   => $r['proto'],
            'contact' => $r['contact'],
            'expires' => $r['expires'],
        ];
    }
    respond_ok(['items' => $items, 'total' => count($items)]);
}

function ext_index(array $args): void
{
    $kw = trim((string) ($_GET['kw'] ?? ''));

    $sql = "SELECT extension, effective_caller_id_name, enabled, call_timeout,
                   number_alias, description, password, max_registrations
            FROM v_extensions WHERE domain_uuid = ?";
    $ps = [domain_uuid()];
    if ($kw !== '') {
        $like = '%' . str_replace(['%', '_'], ['\\%', '\\_'], $kw) . '%';
        $sql .= " AND (extension LIKE ? OR effective_caller_id_name LIKE ?)";
        $ps[] = $like;
        $ps[] = $like;
    }
    $sql .= " ORDER BY extension";

    $st = db()->prepare($sql);
    $st->execute($ps);
    $rows = $st->fetchAll();

    // 语音信箱开关在 v_voicemails，和 ext_show() 同一口径：没行或没开就是 false。
    // 本域一次查完（不是循环里逐条查）；以前这里写死 true，列表值不是真实开关。
    $vst = db()->prepare("SELECT cast(voicemail_id as varchar) FROM v_voicemails
                          WHERE domain_uuid = ? AND voicemail_enabled = 'true'");
    $vst->execute([domain_uuid()]);
    $vmOn = array_fill_keys($vst->fetchAll(PDO::FETCH_COLUMN), true);

    $reg   = reg_map();
    $items = [];
    foreach ($rows as $r) {
        $num  = (string) $r['extension'];
        $regd = $reg[$num] ?? null;
        $items[] = [
            'ext'        => $num,
            'name'       => (string) $r['effective_caller_id_name'],
            'enabled'    => pg_true($r['enabled']),
            'call_timeout' => (int) $r['call_timeout'],
            // 一号一终端：镜像默认 1。0/空 = 跟随 profile 默认（也是 1）。
            'max_registrations' => ext_maxreg($r['max_registrations']),
            'voicemail'  => isset($vmOn[$num]),
            'registered' => $regd !== null,
            'reg_ip'     => $regd['ip'] ?? '',
            'reg_at'     => $regd['expires'] ?? 0,
            'has_password' => trim((string) $r['password']) !== '',
            'password'     => (string) $r['password'],
        ];
    }

    respond_ok(['items' => $items, 'total' => count($items)]);
}

function ext_show(array $args): void
{
    $ext = ext_arg($args);
    $row = ext_ensure($ext);

    $reg  = reg_map();
    $regd = $reg[$ext] ?? null;

    $st = db()->prepare("SELECT voicemail_enabled FROM v_voicemails WHERE cast(voicemail_id as varchar) = ? AND domain_uuid = ? LIMIT 1");
    $st->execute([$ext, domain_uuid()]);
    $vmEnabled = $st->fetchColumn();

    respond_ok([
        'ext'          => $ext,
        'name'         => (string) $row['effective_caller_id_name'],
        'enabled'      => pg_true($row['enabled']),
        'call_timeout' => (int) $row['call_timeout'],
        'max_registrations' => ext_maxreg($row['max_registrations'] ?? null),
        'voicemail'    => $vmEnabled !== false && pg_true($vmEnabled),
        'registered'   => $regd !== null,
        'reg'          => $regd,
        'description'  => (string) $row['description'],
    ]);
}

function ext_create(array $args): void
{
    $b   = body_json();
    $ext = req_str($b, 'ext', 6);
    if (!preg_match('/^\d{3,6}$/', $ext)) {
        throw new ApiError('bad_request', '分机号必须是 3-6 位数字');
    }
    $name = req_str($b, 'name', 60, false);
    if ($name === '') {
        $name = $ext;
    }
    $vmail = array_key_exists('voicemail', $b) ? (bool) $b['voicemail'] : true;
    $on    = array_key_exists('enabled', $b) ? (bool) $b['enabled'] : true;
    // 一号一终端：不传就写 1。传大于 profile 上限的直接拒（实测不生效）。
    $maxreg = array_key_exists('max_registrations', $b) ? (int) $b['max_registrations'] : 1;
    ext_check_maxreg($maxreg);

    // 密码：传了就用传的（要校验），没传按策略生成
    $generated = false;
    $pw        = trim((string) ($b['password'] ?? ''));
    if ($pw === '') {
        $pw        = pwd_generate();
        $generated = true;
    } else {
        $err = pwd_check($pw);
        if ($err !== '') {
            throw new ApiError('bad_request', $err);
        }
    }

    $du = domain_uuid();
    $dom = domain_name();

    $pdo = db();
    $pdo->beginTransaction();
    try {
        $chk = $pdo->prepare("SELECT 1 FROM v_extensions WHERE extension = ? AND domain_uuid = ? LIMIT 1");
        $chk->execute([$ext, $du]);
        if ($chk->fetchColumn()) {
            throw new ApiError('conflict', "分机 $ext 已存在", 409);
        }

        $sql = "INSERT INTO v_extensions (
                    extension_uuid, domain_uuid, extension, password, accountcode,
                    effective_caller_id_name, effective_caller_id_number,
                    outbound_caller_id_name, outbound_caller_id_number,
                    user_context, call_timeout, call_group, enabled, description, insert_date,
                    max_registrations
                ) VALUES (
                    gen_random_uuid(), ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, 25, 'sales', " . ($on ? "true" : "false") . ", ?, now(), ?
                )";
        $pdo->prepare($sql)->execute([
            $du, $ext, $pw, $dom,
            $name, $ext, $name, $ext,
            $dom, 'API 创建', (string) $maxreg,
        ]);

        if ($vmail) {
            $pdo->prepare("INSERT INTO v_voicemails (
                    voicemail_uuid, domain_uuid, voicemail_id, voicemail_password,
                    voicemail_enabled, voicemail_file, voicemail_local_after_email,
                    voicemail_description, insert_date
                ) VALUES (gen_random_uuid(), ?, ?, ?, 'true', 'attach', 'true', ?, now())")
                ->execute([$du, $ext, $ext, 'API 创建']);
        }

        $pdo->commit();
    } catch (ApiError $e) {
        $pdo->rollBack();
        throw $e;
    } catch (Throwable $e) {
        $pdo->rollBack();
        error_log('[pbxapi] ext_create: ' . $e->getMessage());
        throw new ApiError('upstream_error', '创建分机失败：' . $e->getMessage(), 502);
    }

    $sy = sync_conf();
    audit('新建分机', ['ext' => $ext, 'name' => $name, 'voicemail' => $vmail, 'synced' => $sy['ok']]);

    respond_ok([
        'ext'       => $ext,
        'password'  => $pw,
        'generated' => $generated,
        'created'   => true,
        'synced'    => $sy['ok'],
    ]);
}

function ext_update(array $args): void
{
    $ext = ext_arg($args);
    ext_ensure($ext);
    $b = body_json();

    $sets = [];
    $ps   = [];

    if (array_key_exists('name', $b)) {
        $name   = req_str($b, 'name', 60, false);
        $sets[] = 'effective_caller_id_name = ?';
        $ps[]   = $name;
        $sets[] = 'outbound_caller_id_name = ?';
        $ps[]   = $name;
    }
    if (array_key_exists('call_timeout', $b)) {
        $t = max(5, min(120, (int) $b['call_timeout']));
        $sets[] = 'call_timeout = ?';
        $ps[]   = $t;
    }
    if (array_key_exists('max_registrations', $b)) {
        ext_check_maxreg((int) $b['max_registrations']);
        $sets[] = 'max_registrations = ?';
        $ps[]   = (string) (int) $b['max_registrations'];
    }
    if (array_key_exists('enabled', $b)) {
        $sets[] = 'enabled = ' . ((bool) $b['enabled'] ? 'true' : 'false');
    }

    $du = domain_uuid();
    $changed = [];

    // 改终端上限时记下旧值：条目数超过新上限的不会自己消失，
    // 得把该号的注册清掉让它按新规则重注册一次（设备会在下次 REGISTER 时回来）。
    $oldMax = null;
    if (in_array('max_registrations = ?', $sets, true)) {
        $st = db()->prepare("SELECT max_registrations FROM v_extensions WHERE extension = ? AND domain_uuid = ? LIMIT 1");
        $st->execute([$ext, $du]);
        $oldMax = ext_maxreg($st->fetchColumn());
    }

    if ($sets) {
        $ps[] = $ext;
        $ps[] = $du;
        db()->prepare("UPDATE v_extensions SET " . implode(', ', $sets) . " WHERE extension = ? AND domain_uuid = ?")
            ->execute($ps);
        $changed[] = 'extension';
    }

    if (array_key_exists('voicemail', $b)) {
        $want = (bool) $b['voicemail'];
        $st = db()->prepare("SELECT voicemail_uuid FROM v_voicemails WHERE cast(voicemail_id as varchar) = ? AND domain_uuid = ? LIMIT 1");
        $st->execute([$ext, $du]);
        $vmu = $st->fetchColumn();
        if ($vmu) {
            db()->prepare("UPDATE v_voicemails SET voicemail_enabled = " . ($want ? "'true'" : "'false'") . " WHERE voicemail_uuid = ?")
                ->execute([$vmu]);
        } elseif ($want) {
            db()->prepare("INSERT INTO v_voicemails (
                    voicemail_uuid, domain_uuid, voicemail_id, voicemail_password,
                    voicemail_enabled, voicemail_file, voicemail_local_after_email,
                    voicemail_description, insert_date
                ) VALUES (gen_random_uuid(), ?, ?, ?, 'true', 'attach', 'true', ?, now())")
                ->execute([$du, $ext, $ext, 'API 创建']);
        }
        $changed[] = 'voicemail';
    }

    if (!$changed) {
        throw new ApiError('bad_request', '没有可更新的字段');
    }

    $sy = sync_conf();
    if ($oldMax !== null) {
        $st = db()->prepare("SELECT max_registrations FROM v_extensions WHERE extension = ? AND domain_uuid = ? LIMIT 1");
        $st->execute([$ext, $du]);
        $newMax = ext_maxreg($st->fetchColumn());
        if ($newMax !== $oldMax) {
            fs_cli('sofia profile internal flush_inbound_reg ' . $ext . '@' . domain_name(), 5);
        }
    }
    audit('修改分机', ['ext' => $ext, 'fields' => array_keys($b), 'synced' => $sy['ok']]);
    respond_ok(['ext' => $ext, 'updated' => $changed, 'synced' => $sy['ok']]);
}

function ext_delete(array $args): void
{
    $ext = ext_arg($args);
    ext_ensure($ext);
    $du = domain_uuid();

    $pdo = db();
    $pdo->beginTransaction();
    try {
        $pdo->prepare("DELETE FROM v_voicemails WHERE cast(voicemail_id as varchar) = ? AND domain_uuid = ?")->execute([$ext, $du]);
        $pdo->prepare("DELETE FROM v_extensions WHERE extension = ? AND domain_uuid = ?")->execute([$ext, $du]);
        $pdo->commit();
    } catch (Throwable $e) {
        $pdo->rollBack();
        throw new ApiError('upstream_error', '删除失败：' . $e->getMessage(), 502);
    }

    $sy = sync_conf();
    audit('删除分机', ['ext' => $ext, 'synced' => $sy['ok']]);
    respond_ok(['ext' => $ext, 'deleted' => true, 'synced' => $sy['ok']]);
}

function ext_password(array $args): void
{
    $ext = ext_arg($args);
    ext_ensure($ext);
    $b = body_json();

    $generated = false;
    $pw        = trim((string) ($b['password'] ?? ''));
    if ($pw === '') {
        $pw        = pwd_generate();
        $generated = true;
    } else {
        $err = pwd_check($pw);
        if ($err !== '') {
            throw new ApiError('bad_request', $err);
        }
    }

    db()->prepare("UPDATE v_extensions SET password = ? WHERE extension = ? AND domain_uuid = ?")
        ->execute([$pw, $ext, domain_uuid()]);

    $sy = sync_conf();
    audit('改分机密码', ['ext' => $ext, 'password' => '***', 'generated' => $generated, 'synced' => $sy['ok']]);

    respond_ok([
        'ext'       => $ext,
        'password'  => $pw,
        'generated' => $generated,
        'synced'    => $sy['ok'],
    ]);
}

function ext_enabled(array $args): void
{
    $ext = ext_arg($args);
    ext_ensure($ext);
    $b = body_json();
    if (!array_key_exists('enabled', $b)) {
        throw new ApiError('bad_request', '缺少 enabled');
    }
    $on = (bool) $b['enabled'];

    db()->prepare("UPDATE v_extensions SET enabled = " . ($on ? 'true' : 'false') . " WHERE extension = ? AND domain_uuid = ?")
        ->execute([$ext, domain_uuid()]);

    if (!$on) {
        // 停用要立刻生效：配置重载 + 踢掉现有注册
        fs_cli('sofia profile internal flush_inbound_reg ' . $ext . '@' . domain_name(), 5);
    }

    $sy = sync_conf();
    audit($on ? '启用分机' : '停用分机', ['ext' => $ext, 'synced' => $sy['ok']]);
    respond_ok(['ext' => $ext, 'enabled' => $on, 'synced' => $sy['ok']]);
}
