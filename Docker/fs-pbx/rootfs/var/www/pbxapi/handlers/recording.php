<?php
/**
 * 通话录音：元数据、直取流、签名短链。
 *
 * 三条铁律：
 *  1. 只认真实存在的 CDR 行 —— 没有这通电话就没有录音可取，防止有人拿接口当文件浏览器。
 *  2. 只允许读录音根目录内的普通文件 —— uuid 先过正则，拼出的路径再用 realpath 校验，
 *     挡住 ../ 与软链。
 *  3. 发流不经过 PHP —— 校验完直接 X-Accel-Redirect 交给 nginx，
 *     这样 Range、断点续传、ETag 全是 nginx 原生的，几十兆也不占 PHP 内存。
 *
 * 格式：本机 record_ext=mp3，接口如实报 audio/mpeg，不假装是 wav、也不做转码。
 */
declare(strict_types=1);

/** 允许的录音后缀，按优先级 */
const REC_EXTS = ['mp3', 'wav', 'ogg'];

const REC_MIME = [
    'mp3' => 'audio/mpeg',
    'wav' => 'audio/wav',
    'ogg' => 'audio/ogg',
];

/** 容器内的录音根目录。可用 FPBX_REC_DIR 覆盖（测试用），默认与 compose 挂载一致。 */
function rec_root(): string
{
    $e = getenv('PBX_REC_DIR');
    return ($e !== false && $e !== '') ? $e : '/var/lib/freeswitch/recordings';
}

/** uuid 只接受标准 36 位格式，别的形态一律不进入路径拼接 */
function rec_uuid(string $u): string
{
    $u = trim($u);
    if (!preg_match('/^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/', $u)) {
        throw new ApiError('bad_request', 'uuid 格式不对，应为 8-4-4-4-12 的标准 UUID', 400);
    }
    return strtolower($u);
}

/** v_xml_cdr 的列名集合。表由 FreeSWITCH 运行时创建，列名只能问库，不能猜。 */
function cdr_columns(): array
{
    static $cols = null;
    if ($cols !== null) {
        return $cols;
    }
    $st = db()->query(
        "SELECT column_name FROM information_schema.columns
          WHERE table_name = 'v_xml_cdr'"
    );
    $cols = array_map('strval', array_column($st->fetchAll(), 'column_name'));
    return $cols;
}

/** 取一条 CDR。不存在就 404，不返回半截数据。 */
function cdr_find(string $uuid): array
{
    $cols = cdr_columns();
    $want = ['xml_cdr_uuid', 'start_stamp', 'answer_stamp', 'end_stamp',
             'duration', 'billsec', 'caller_id_number', 'destination_number', 'direction'];

    // 录音线索列存在就一起带出来，缺了就跳过
    foreach (['record_path', 'record_name', 'recording_file', 'recording_path'] as $c) {
        if (in_array($c, $cols, true)) {
            $want[] = $c;
        }
    }
    $want = array_values(array_unique(array_intersect($want, $cols)));
    if (!in_array('xml_cdr_uuid', $want, true)) {
        throw new ApiError('upstream_error', '话单表结构异常', 502);
    }

    $sql = 'SELECT ' . implode(', ', $want) . ' FROM v_xml_cdr
             WHERE xml_cdr_uuid = ?::uuid AND domain_uuid = ?::uuid
             LIMIT 1';
    $st = db()->prepare($sql);
    $st->execute([$uuid, domain_uuid()]);
    $row = $st->fetch();

    if (!is_array($row)) {
        throw new ApiError('cdr_not_found', '没有这条通话记录', 404);
    }
    return $row;
}

/** 把真实文件包装成元数据；path 已确认在根目录内 */
function rec_meta(string $abs, string $root, array $row): array
{
    $ext = strtolower(pathinfo($abs, PATHINFO_EXTENSION));
    $size = (int) @filesize($abs);
    return [
        'abs'      => $abs,
        'rel'      => ltrim(substr($abs, strlen($root)), '/'),
        'size'     => $size,
        'mtime'    => (int) @filemtime($abs),
        'format'   => $ext,
        'mime'     => REC_MIME[$ext] ?? 'application/octet-stream',
        'duration' => (int) ($row['billsec'] ?? 0) > 0
            ? (int) $row['billsec']
            : (int) ($row['duration'] ?? 0),
    ];
}

/** 候选路径里取第一个真实存在、且落在录音根目录内的文件 */
function rec_hit(array $paths, string $root, array $row): ?array
{
    foreach ($paths as $p) {
        if ($p === '' || !@is_file($p)) {
            continue;
        }
        $rp = realpath($p);
        if ($rp !== false && strpos($rp, $root . '/') === 0) {
            return rec_meta($rp, $root, $row);
        }
    }
    return null;
}

/**
 * 按 FreeSWITCH 的归档约定推出候选路径。
 *
 * 实际落盘位置（线上核对过）：
 *   <根>/<域名>/archive/<年>/<Mon>/<日>/<uuid>.mp3
 * 日期用的是 FreeSWITCH 进程的本地时区（线上是 +08），而 CDR 里的 start_stamp 是 UTC，
 * 所以两个时区都试，并且前后各放一天兜住跨零点。
 */
function rec_paths_archived(string $uuid, array $row, string $root): array
{
    $ts = strtotime((string) ($row['start_stamp'] ?? ''));
    if ($ts === false || $ts <= 0) {
        return [];
    }
    $domain = trim((string) (api_conf()['domain'] ?? ''), '/');
    $mid    = $domain !== '' ? '/' . $domain : '';

    $out = [];
    foreach ([-1, 0, 1] as $d) {
        foreach ([0, 8] as $tz) {
            $t = $ts + $d * 86400 + $tz * 3600;
            foreach (REC_EXTS as $e) {
                $out[] = $root . $mid . '/archive/' . gmdate('Y', $t) . '/' . gmdate('M', $t)
                       . '/' . gmdate('d', $t) . '/' . $uuid . '.' . $e;
            }
        }
    }
    return array_values(array_unique($out));
}

/** 在根目录内找这个 uuid 的录音；找不到返回 null（交给调用方决定 404 还是 available:false） */
function rec_try(string $uuid, array $row): ?array
{
    $root = realpath(rec_root());
    if ($root === false || !is_dir($root)) {
        return null;
    }

    // 1) CDR 自己记的文件名，最准
    $cand = [];
    if (isset($row['record_path'], $row['record_name'])) {
        $rp = rtrim((string) $row['record_path'], '/');
        $rn = ltrim((string) $row['record_name'], '/');
        if ($rn !== '') {
            $cand[] = ($rp !== '' ? $rp : $root) . '/' . $rn;
        }
    }
    foreach (['recording_file', 'recording_path'] as $k) {
        if (!empty($row[$k])) {
            $v = (string) $row[$k];
            $cand[] = ($v[0] === '/') ? $v : $root . '/' . $v;
        }
    }
    if (($m = rec_hit($cand, $root, $row)) !== null) {
        return $m;
    }

    // 2) 归档约定：<域>/archive/<年>/<Mon>/<日>/<uuid>.<ext>（线上真实位置）
    if (($m = rec_hit(rec_paths_archived($uuid, $row, $root), $root, $row)) !== null) {
        return $m;
    }

    // 3) 平铺命名：<uuid>.<ext>
    $flat = [];
    foreach (REC_EXTS as $e) {
        $flat[] = $root . '/' . $uuid . '.' . $e;
    }
    if (($m = rec_hit($flat, $root, $row)) !== null) {
        return $m;
    }

    // 4) 兜底扫描：目录结构万一变了（换了域、换了分目录规则）还能找到。
    //    限深度、限数量、只认以 uuid 开头的音频，防止目录被塞满时把接口拖死。
    $seen  = 0;
    $limit = 20000;
    try {
        $it = new RecursiveIteratorIterator(
            new RecursiveDirectoryIterator($root, FilesystemIterator::SKIP_DOTS),
            RecursiveIteratorIterator::LEAVES_ONLY
        );
        $it->setMaxDepth(6);
        foreach ($it as $f) {
            if (++$seen > $limit) {
                break;
            }
            if (!$f->isFile()) {
                continue;
            }
            $name = strtolower($f->getFilename());
            $ext  = strtolower($f->getExtension());
            if (strpos($name, $uuid) === 0 && in_array($ext, REC_EXTS, true)) {
                $rp = $f->getRealPath();
                if ($rp !== false && strpos($rp, $root . '/') === 0) {
                    return rec_meta($rp, $root, $row);
                }
            }
        }
    } catch (Throwable $e) {
        // 扫描失败不致命：当作没有录音处理
    }

    return null;
}

/** 取录音，取不到就抛 404（带 state，调用方据此区分"还没生成"） */
function rec_require(string $uuid, array $row): array
{
    $m = rec_try($uuid, $row);
    if ($m === null) {
        throw new ApiError('not_ready', '这通电话暂时没有录音文件（可能未开启录音，或还没落盘）', 404);
    }
    return $m;
}

/** 录音签名密钥。首启由 fs-pbx-api-init.sh 生成，0600。 */
function rec_key(): string
{
    $f = PBXAPI_DATA . '/recording.key';
    $k = @file_get_contents($f);
    if (!is_string($k) || strlen(trim($k)) < 32) {
        error_log('[pbxapi] recording.key 缺失或过短');
        throw new ApiError('upstream_error', '录音签名密钥未初始化', 502);
    }
    return trim($k);
}

function rec_sign(string $uuid, int $exp): string
{
    return hash_hmac('sha256', 'rec|' . $uuid . '|' . $exp, rec_key());
}

/** 下载文件名：主叫-被叫-时间.ext，人一眼能看懂，也自带"这是 mp3"的证据 */
function rec_filename(array $row, array $m): string
{
    $from = preg_replace('/[^0-9A-Za-z_+*#-]/', '', (string) ($row['caller_id_number'] ?? '')) ?: 'unknown';
    $to   = preg_replace('/[^0-9A-Za-z_+*#-]/', '', (string) ($row['destination_number'] ?? '')) ?: 'unknown';
    $ts   = (string) ($row['start_stamp'] ?? '');
    $ts   = preg_replace('/[^0-9]/', '', $ts);
    $ts   = $ts !== '' ? substr($ts, 0, 14) : date('YmdHis');
    return $from . '-' . $to . '-' . $ts . '.' . $m['format'];
}

/** 把请求交给 nginx 发流。Range / 206 / ETag 都由 nginx 处理。 */
function rec_stream(array $row, array $m, string $uuid, string $via, bool $download = false): void
{
    $fn  = rec_filename($row, $m);
    $rel = implode('/', array_map('rawurlencode', explode('/', $m['rel'])));

    audit('下载录音', [
        'uuid'   => $uuid,
        'file'   => $m['rel'],
        'bytes'  => $m['size'],
        'via'    => $via,
    ]);

    if (!headers_sent()) {
        header('Content-Type: ' . $m['mime']);
        header('Content-Disposition: ' . ($download ? 'attachment' : 'inline') . '; filename="' . $fn . '"');
        header('Cache-Control: private, max-age=0, no-store');
        header('Accept-Ranges: bytes');
        header('X-Content-Type-Options: nosniff');
        // 让调用方不用解析文件就知道是什么格式
        header('X-Recording-Format: ' . $m['format']);
        header('X-Recording-Mime: ' . $m['mime']);
        header('X-Recording-Bytes: ' . $m['size']);
        header('X-Recording-Uuid: ' . $uuid);
        header('X-Accel-Redirect: /_rec/' . $rel);
    }
    exit;
}

/** 签名短链的限流：按来源 IP，独立文件，不和 token 限流互相干扰 */
function rec_rate_ip(int $limit = 120): void
{
    $ip = caller_ip();
    $f  = PBXAPI_DATA . '/rec_rl.json';
    $fp = @fopen($f, 'c+');
    if (!$fp) {
        return;
    }
    flock($fp, LOCK_EX);
    $raw = stream_get_contents($fp);
    $d   = $raw ? (json_decode($raw, true) ?: []) : [];
    $now = time();

    $win = $d[$ip] ?? ['t' => $now, 'c' => 0];
    if ($now - (int) $win['t'] >= 60) {
        $win = ['t' => $now, 'c' => 0];
    }
    $win['c'] = (int) $win['c'] + 1;
    $d[$ip]   = $win;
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

/** 对外可访问的根地址。签名链接必须能被调用方直接打开，所以按请求本身的 Host 拼。 */
function rec_base_url(): string
{
    $https = (!empty($_SERVER['HTTPS']) && $_SERVER['HTTPS'] !== 'off')
        || (($_SERVER['HTTP_X_FORWARDED_PROTO'] ?? '') === 'https');
    $host  = (string) ($_SERVER['HTTP_HOST'] ?? '');
    if ($host === '') {
        $host = '127.0.0.1:' . (getenv('FPBX_WEB_PORT') ?: '8060');
    }
    return ($https ? 'https' : 'http') . '://' . $host;
}

/** 录音块的公共字段，元数据接口与建链接口都用它，避免两处说法不一致 */
function rec_brief(array $row, ?array $m): array
{
    if ($m === null) {
        return [
            'available' => false,
            'state'     => 'not_ready',
            'format'    => null,
            'mime'      => null,
            'bytes'     => 0,
            'duration'  => (int) (($row['billsec'] ?? 0) > 0 ? $row['billsec'] : ($row['duration'] ?? 0)),
            'hint'      => '未找到录音文件：可能这通电话没开录音，或已过保留期被清理',
        ];
    }
    return [
        'available' => true,
        'state'     => 'ready',
        'format'    => $m['format'],
        'mime'      => $m['mime'],
        'bytes'     => $m['size'],
        'duration'  => $m['duration'],
        'recorded_at' => gmdate('c', $m['mtime']),
    ];
}

// ---------------------------------------------------------------- handlers

/** GET /api/v1/cdr/{uuid} —— 单条话单 + 录音可用性 */
function cdr_show(array $args): void
{
    $uuid = rec_uuid((string) ($args['uuid'] ?? ''));
    $row  = cdr_find($uuid);
    $m    = rec_try($uuid, $row);

    $fmt = function ($v): string {
        if ($v === null || $v === '') {
            return '';
        }
        try {
            return (new DateTime((string) $v))->format('Y-m-d H:i:s');
        } catch (Throwable $e) {
            return (string) $v;
        }
    };

    respond_ok([
        'uuid'       => $uuid,
        'direction'  => (string) ($row['direction'] ?? ''),
        'from'       => (string) ($row['caller_id_number'] ?? ''),
        'to'         => (string) ($row['destination_number'] ?? ''),
        'start'      => $fmt($row['start_stamp'] ?? ''),
        'answer'     => $fmt($row['answer_stamp'] ?? ''),
        'end'        => $fmt($row['end_stamp'] ?? ''),
        'duration'   => (int) ($row['duration'] ?? 0),
        'billsec'    => (int) ($row['billsec'] ?? 0),
        'recording'  => rec_brief($row, $m),
    ]);
}

/** GET /api/v1/cdr/{uuid}/recording —— 带 token 直接取流 */
function cdr_recording(array $args): void
{
    $uuid = rec_uuid((string) ($args['uuid'] ?? ''));
    $row  = cdr_find($uuid);
    $m    = rec_require($uuid, $row);
    $dl   = isset($_GET['download']) && $_GET['download'] !== '0';
    rec_stream($row, $m, $uuid, 'token', $dl);
}

/** POST /api/v1/cdr/{uuid}/recording/link —— 换一条短期签名链接 */
function cdr_recording_link(array $args): void
{
    $uuid = rec_uuid((string) ($args['uuid'] ?? ''));
    $row  = cdr_find($uuid);
    $m    = rec_require($uuid, $row);

    $ttl = req_int($_GET, 'ttl', 300);
    $ttl = max(60, min(3600, $ttl));
    $exp = time() + $ttl;
    $sig = rec_sign($uuid, $exp);

    $url = rec_base_url() . '/api/v1/recording/' . $uuid
         . '?exp=' . $exp . '&sig=' . $sig;

    audit('生成录音短链', ['uuid' => $uuid, 'ttl' => $ttl]);

    respond_ok([
        'uuid'       => $uuid,
        'url'        => $url,
        'expires_at' => $exp,
        'ttl'        => $ttl,
        'recording'  => rec_brief($row, $m),
    ]);
}

/** GET /api/v1/recording/{uuid}?exp=&sig= —— 签名链接落地页，无需 token */
function cdr_recording_signed(array $args): void
{
    $uuid = rec_uuid((string) ($args['uuid'] ?? ''));
    $exp  = req_int($_GET, 'exp', 0);
    $sig  = (string) ($_GET['sig'] ?? '');

    if ($exp <= 0 || $sig === '') {
        throw new ApiError('bad_request', '缺少 exp 或 sig', 400);
    }
    if ($exp < time()) {
        throw new ApiError('link_expired', '链接已过期，请重新生成', 403);
    }
    if (!hash_equals(rec_sign($uuid, $exp), $sig)) {
        throw new ApiError('bad_signature', '签名无效', 403);
    }

    rec_rate_ip();

    $GLOBALS['__token_name'] = 'signed-link';
    $row = cdr_find($uuid);
    $m   = rec_require($uuid, $row);
    $dl  = isset($_GET['download']) && $_GET['download'] !== '0';
    rec_stream($row, $m, $uuid, 'signed-link', $dl);
}
