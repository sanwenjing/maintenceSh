<?php
/**
 * 话单。
 */
declare(strict_types=1);

function cdr_index(array $args): void
{
    $limit = req_int($_GET, 'limit', 50);
    $limit = max(1, min(500, $limit));

    $where = ['domain_uuid = ?'];
    $ps    = [domain_uuid()];

    $from = trim((string) ($_GET['from'] ?? ''));
    if ($from !== '' && preg_match('/^\d{4}-\d{2}-\d{2}$/', $from)) {
        $where[] = 'start_stamp >= ?::date';
        $ps[]    = $from;
    }
    $to = trim((string) ($_GET['to'] ?? ''));
    if ($to !== '' && preg_match('/^\d{4}-\d{2}-\d{2}$/', $to)) {
        $where[] = 'start_stamp < (?::date + interval \'1 day\')';
        $ps[]    = $to;
    }

    $ext = trim((string) ($_GET['ext'] ?? ''));
    if ($ext !== '' && preg_match('/^\d{1,8}$/', $ext)) {
        $where[] = '(caller_id_number = ? OR destination_number = ?)';
        $ps[]    = $ext;
        $ps[]    = $ext;
    }

    $dir = strtolower(trim((string) ($_GET['direction'] ?? '')));
    if (in_array($dir, ['inbound', 'outbound', 'local'], true)) {
        $where[] = 'direction = ?';
        $ps[]    = $dir;
    }

    $sql = "SELECT xml_cdr_uuid AS uuid, direction, caller_id_name, caller_id_number, destination_number,
                   start_stamp, answer_stamp, end_stamp, duration, billsec,
                   hangup_cause, network_addr
            FROM v_xml_cdr
            WHERE " . implode(' AND ', $where) . "
            ORDER BY start_stamp DESC
            LIMIT " . $limit;

    $st = db()->prepare($sql);
    $st->execute($ps);
    $rows = $st->fetchAll();

    // 录音索引按目录聚合，一次 glob 一天，别逐行 stat
    $recIdx = rec_index_batch($rows);

    $items = [];
    foreach ($rows as $r) {
        $uuid = strtolower((string) $r['uuid']);
        $hit  = $recIdx[$uuid] ?? null;
        $items[] = [
            'uuid'       => (string) $r['uuid'],
            'direction'  => (string) $r['direction'],
            'from_name'  => (string) $r['caller_id_name'],
            'from'       => (string) $r['caller_id_number'],
            'to'         => (string) $r['destination_number'],
            'start'      => (string) $r['start_stamp'],
            'answer'     => (string) ($r['answer_stamp'] ?? ''),
            'duration'   => (int) $r['duration'],
            'billsec'    => (int) $r['billsec'],
            'cause'      => (string) $r['hangup_cause'],
            'src_ip'     => (string) $r['network_addr'],
            // 有录音就能直接拿 uuid 走 /recording 或换短链，省掉逐条查详情
            'has_recording' => $hit !== null,
            'rec_bytes'     => $hit['bytes'] ?? null,
            'rec_format'    => $hit['format'] ?? null,
        ];
    }

    respond_ok(['items' => $items, 'total' => count($items)]);
}
