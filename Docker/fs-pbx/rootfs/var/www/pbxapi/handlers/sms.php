<?php
/**
 * SIP 短信记录（v_pbx_sms）。
 *
 * 只记 text/plain 的正文；图片/语音/文件只留一行元数据（recorded=false，body 为空）。
 * 送达回执（message/imdn+xml）不入库。
 */
declare(strict_types=1);

function sms_index(array $args): void
{
    $limit = req_int($_GET, 'limit', 50);
    $limit = max(1, min(500, $limit));

    $where = ['1 = 1'];
    $ps    = [];

    $from = trim((string) ($_GET['from'] ?? ''));
    if ($from !== '' && preg_match('/^\d{4}-\d{2}-\d{2}$/', $from)) {
        $where[] = 'created_at >= ?::date';
        $ps[]    = $from;
    }
    $to = trim((string) ($_GET['to'] ?? ''));
    if ($to !== '' && preg_match('/^\d{4}-\d{2}-\d{2}$/', $to)) {
        $where[] = 'created_at < (?::date + interval \'1 day\')';
        $ps[]    = $to;
    }

    $ext = trim((string) ($_GET['ext'] ?? ''));
    if ($ext !== '' && preg_match('/^\d{1,8}$/', $ext)) {
        $where[] = '(from_number = ? OR to_number = ?)';
        $ps[]    = $ext;
        $ps[]    = $ext;
    }

    $kw = trim((string) ($_GET['kw'] ?? ''));
    if ($kw !== '') {
        $where[] = 'body ILIKE ?';
        $ps[]    = '%' . $kw . '%';
    }

    $only_text = strtolower(trim((string) ($_GET['only_text'] ?? '')));
    if (in_array($only_text, ['1', 'true', 'yes'], true)) {
        $where[] = 'recorded = true';
    }

    $sql = "SELECT sms_uuid::text AS uuid, from_number, to_number, content_type,
                   body, body_bytes, recorded, created_at
            FROM v_pbx_sms
            WHERE " . implode(' AND ', $where) . "
            ORDER BY created_at DESC
            LIMIT " . $limit;

    try {
        $st = db()->prepare($sql);
        $st->execute($ps);
        $rows = $st->fetchAll();
    } catch (Throwable $e) {
        // 表还没建（一条短信都没来过）
        respond_ok(['items' => [], 'total' => 0]);
        return;
    }

    $items = [];
    foreach ($rows as $r) {
        $items[] = [
            'uuid'         => (string) $r['uuid'],
            'from'         => (string) $r['from_number'],
            'to'           => (string) $r['to_number'],
            'content_type' => (string) $r['content_type'],
            'text'         => (string) ($r['body'] ?? ''),
            'bytes'        => (int) $r['body_bytes'],
            'recorded'     => $r['recorded'] === true || $r['recorded'] === 't',
            'created_at'   => (string) $r['created_at'],
        ];
    }

    respond_ok(['items' => $items, 'total' => count($items)]);
}
