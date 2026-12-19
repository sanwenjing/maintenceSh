<?php
/*
	短信记录（fs-pbx 本机扩展，不属于上游 FusionPBX）

	读 v_pbx_sms：FreeSWITCH mod_sms 的 chatplan 调 /usr/local/lua/pbx_sms_log.lua
	收到的每条 MESSAGE 记一行。只保留最近 30 天（FPBX_KEEP_SMS_DAYS），
	回执不记，非文本消息只记元数据（recorded=false，正文为空）。
	库里 created_at 是 timestamptz（UTC），页面统一换算成北京时间显示。
*/

require_once dirname(__DIR__, 2) . "/resources/require.php";
require_once "resources/check_auth.php";

// 权限：pbx_sms_view 由启动脚本插入；新权限要重新登录才进 session，
// 所以这里对 superadmin 直接放行，避免刚装好就被挡在门外。
$is_admin = permission_exists('pbx_sms_view')
	|| in_array('superadmin', (array) ($_SESSION['groups'] ?? []), true)
	|| (($_SESSION['user']['user_level'] ?? '') === 'superadmin');
if (!$is_admin) {
	echo "access denied";
	exit;
}

// ---- 过滤条件 ----
$f_from = trim((string) ($_GET['from'] ?? ''));
$f_to   = trim((string) ($_GET['to'] ?? ''));
$f_num  = trim((string) ($_GET['num'] ?? ''));
$f_kw   = trim((string) ($_GET['kw'] ?? ''));
$f_text = !empty($_GET['only_text']);
$per_page = (int) ($_GET['per_page'] ?? 20);
if (!in_array($per_page, [20, 50, 100], true)) {
	$per_page = 20;
}
$page = max(1, (int) ($_GET['page'] ?? 1));

$date_re = '/^\d{4}-\d{2}-\d{2}$/';
if (!preg_match($date_re, $f_from)) {
	$f_from = '';
}
if (!preg_match($date_re, $f_to)) {
	$f_to = '';
}
if (strlen($f_kw) > 100) {
	$f_kw = substr($f_kw, 0, 100);
}
if (strlen($f_num) > 64) {
	$f_num = substr($f_num, 0, 64);
}

// ---- 组装 where ----
$where = [];
$params = [];
if ($f_from !== '') {
	$where[] = "(created_at at time zone 'Asia/Shanghai')::date >= cast(:f_from as date)";
	$params['f_from'] = $f_from;
}
if ($f_to !== '') {
	$where[] = "(created_at at time zone 'Asia/Shanghai')::date <= cast(:f_to as date)";
	$params['f_to'] = $f_to;
}
if ($f_num !== '') {
	$where[] = "(from_number = :f_num_from or to_number = :f_num_to)";
	$params['f_num_from'] = $f_num;
	$params['f_num_to']   = $f_num;
}
if ($f_kw !== '') {
	$where[] = "strpos(lower(coalesce(body, '')), lower(cast(:f_kw as text))) > 0";
	$params['f_kw'] = $f_kw;
}
if ($f_text) {
	$where[] = "recorded = true";
}
$wsql = $where ? (' where ' . implode(' and ', $where)) : '';

// ---- 总数与当前页 ----
$total = (int) $database->select("select count(*) from v_pbx_sms" . $wsql, $params, 'column');
$pages = max(1, (int) ceil($total / $per_page));
if ($page > $pages) {
	$page = $pages;
}
$offset = ($page - 1) * $per_page;

$sql = "select sms_uuid, direction, from_number, to_number, content_type, body, body_bytes, recorded,
               to_char(created_at at time zone 'Asia/Shanghai', 'YYYY-MM-DD HH24:MI:SS') as created_local
        from v_pbx_sms" . $wsql . "
        order by created_at desc
        limit " . (int) $per_page . " offset " . (int) $offset;
$rows = $database->select($sql, $params, 'all');
if (!is_array($rows)) {
	$rows = [];
}

// 号码下拉：表里出现过的所有号码（主叫或被叫）
$nums = [];
$nres = $database->select(
	"select distinct n from (
	   select from_number as n from v_pbx_sms
	   union
	   select to_number as n from v_pbx_sms
	 ) t where n is not null and n <> '' order by 1",
	null,
	'all'
);
if (is_array($nres)) {
	foreach ($nres as $nr) {
		if (isset($nr['n']) && $nr['n'] !== '') {
			$nums[] = (string) $nr['n'];
		}
	}
}

// 保留的过滤条件（翻页链接用）
$keep = [];
foreach (['from' => $f_from, 'to' => $f_to, 'num' => $f_num, 'kw' => $f_kw] as $k => $v) {
	if ($v !== '') {
		$keep[$k] = $v;
	}
}
if ($f_text) {
	$keep['only_text'] = '1';
}
if ($per_page !== 20) {
	$keep['per_page'] = $per_page;
}
$page_url = function (int $p) use ($keep): string {
	return 'sms.php?' . http_build_query(array_merge($keep, ['page' => $p]));
};
$has_filter = (bool) $keep;

$document['title'] = '短信记录';

// 版本和接口同一个来源：/etc/pbx-build.json。
$__build = json_decode((string) @file_get_contents('/etc/pbx-build.json'), true);
if (!is_array($__build)) {
	$__build = [];
}
$__v_api    = htmlspecialchars((string) ($__build['api_version'] ?? '?'));
$__v_image  = htmlspecialchars((string) ($__build['image_version'] ?? '?'));
$__v_commit = htmlspecialchars((string) ($__build['image_commit'] ?? ''));
$__v_fs     = htmlspecialchars((string) ($__build['freeswitch_version'] ?? '?'));
$__v_fpbx   = htmlspecialchars((string) ($__build['fusionpbx_version'] ?? '?'));
require_once "resources/header.php";
?>

<style>
	/* 与站点风格对齐：白卡 + 1px 浅边 + 6px 圆角 + 极淡投影，强调色只用一个蓝 */
	.sms-card .card-header h3 { font-size:19px; font-weight:600; color:#26313f; margin:0; }
	.sms-card .card-header .hint { font-size:12.5px; color:#7d8896; }

	.sms-box { background:#fff; border:1px solid #e5e9ef; border-radius:6px;
	           padding:14px 16px; margin-bottom:14px; box-shadow:0 1px 3px rgba(28,48,76,.05); }
	.sms-box .sms-title { font-size:14px; font-weight:600; color:#26313f; margin-bottom:12px; }
	.sms-box label.fl { display:block; font-size:12px; color:#7d8896; margin-bottom:4px; }
	.sms-box input[type=text], .sms-box input[type=date], .sms-box select {
		height:32px; font-size:13px; border:1px solid #d3dae3; border-radius:6px; margin:0; }
	.sms-box input[type=text]:focus, .sms-box input[type=date]:focus, .sms-box select:focus {
		border-color:#2d7ff9; box-shadow:0 0 0 2px rgba(45,127,249,.12); outline:none; }
	.sms-tip { font-size:12px; color:#7d8896; margin-top:8px; line-height:1.7; }

	.sms-stat { display:flex; align-items:center; gap:10px; margin:0 0 10px; font-size:12.5px; color:#5a6b7f; }
	.sms-stat .n { font-weight:600; color:#26313f; }

	table.sms-tab { width:100%; min-width:900px; margin:0; background:#fff;
	                border:1px solid #e5e9ef; border-radius:6px; border-collapse:separate; border-spacing:0; }
	table.sms-tab th { background:#f6f8fb; color:#3c4858; font-size:12.5px; font-weight:600;
	                   padding:9px 10px; border-bottom:1px solid #e6ebf1; text-align:left; white-space:nowrap; }
	table.sms-tab td { font-size:13px; color:#3c4858; padding:9px 10px;
	                   border-bottom:1px solid #f0f3f7; vertical-align:top; white-space:nowrap; }
	table.sms-tab tbody tr:last-child td { border-bottom:0; }
	table.sms-tab tbody tr:hover td { background:#f9fbff; }
	table.sms-tab td.time { color:#5a6b7f; font-family:Consolas, "Courier New", monospace; font-size:12px; }
	table.sms-tab td.num { font-weight:600; color:#26313f; }
	table.sms-tab td.dim { color:#7d8896; }
	table.sms-tab td.bytes { color:#7d8896; text-align:right; font-family:Consolas, "Courier New", monospace; font-size:12px; }
	table.sms-tab td.body { white-space:normal; word-break:break-word; min-width:300px; max-width:620px; line-height:1.7; }
	table.sms-tab td.body .note { color:#98a4b3; font-size:12px; }
	table.sms-tab td.body .rawtype { display:block; color:#98a4b3; font-size:11px; margin-top:2px; }

	.sms-chip { display:inline-block; padding:1px 8px; border-radius:10px; font-size:11.5px;
	            line-height:18px; border:1px solid; white-space:nowrap; }
	.sms-chip.on  { color:#2f9e44; background:#eaf7ee; border-color:#c6e8cf; }
	.sms-chip.gray{ color:#6b7b90; background:#f2f4f7; border-color:#e2e7ee; }

	.sms-pager { display:flex; align-items:center; gap:8px; justify-content:flex-end;
	             margin-top:12px; font-size:12.5px; color:#5a6b7f; }
	.sms-pager a, .sms-pager span.cur, .sms-pager span.off { display:inline-block; min-width:28px; text-align:center;
	             padding:3px 8px; border-radius:3px; border:1px solid #e5e9ef; background:#fff;
	             color:#3c4858; text-decoration:none; }
	.sms-pager span.cur { background:#2d7ff9; border-color:#2d7ff9; color:#fff; font-weight:600; }
	.sms-pager span.off { color:#b6c0cc; }
	.sms-pager span.dot { color:#98a4b3; padding:0 2px; }
	.sms-pager a:hover { background:#f5f8fd; text-decoration:none; }
</style>

<div class="card sms-card">
	<div class="card-header">
		<h3>短信记录
			<span class="hint" style="font-weight:400; font-size:12px; margin-left:8px;">API <?php echo $__v_api; ?> · 镜像 <?php echo $__v_image; ?><?php echo $__v_commit !== '' ? ' (' . $__v_commit . ')' : ''; ?> · FreeSWITCH <?php echo $__v_fs; ?> / FusionPBX <?php echo $__v_fpbx; ?></span>
		</h3>
		<span class="hint" style="margin-left:10px;">经过本机 PBX 的短信：收到的和发出去的都在这里，一条一行</span>
	</div>
	<div class="card-body">

		<!-- 筛选 -->
		<div class="sms-box">
			<form method="get" action="sms.php" style="margin:0;">
				<div style="display:flex; flex-wrap:wrap; gap:14px; align-items:flex-end;">
					<div>
						<label class="fl">起始日期</label>
						<input type="date" name="from" value="<?php echo htmlspecialchars($f_from); ?>" style="width:150px;">
					</div>
					<div>
						<label class="fl">结束日期</label>
						<input type="date" name="to" value="<?php echo htmlspecialchars($f_to); ?>" style="width:150px;">
					</div>
					<div>
						<label class="fl">号码（主叫 / 被叫）</label>
						<select name="num" style="width:170px;">
							<option value="">全部号码</option>
<?php foreach ($nums as $n) { ?>
							<option value="<?php echo htmlspecialchars($n); ?>"<?php echo $n === $f_num ? ' selected' : ''; ?>><?php echo htmlspecialchars($n); ?></option>
<?php } ?>
<?php if ($f_num !== '' && !in_array($f_num, $nums, true)) { ?>
							<option value="<?php echo htmlspecialchars($f_num); ?>" selected><?php echo htmlspecialchars($f_num); ?></option>
<?php } ?>
						</select>
					</div>
					<div>
						<label class="fl">正文关键词</label>
						<input type="text" name="kw" value="<?php echo htmlspecialchars($f_kw); ?>" placeholder="包含的字或词" style="width:200px;">
					</div>
					<div>
						<label class="fl">每页</label>
						<select name="per_page" style="width:96px;">
<?php foreach ([20, 50, 100] as $pp) { ?>
							<option value="<?php echo $pp; ?>"<?php echo $pp === $per_page ? ' selected' : ''; ?>><?php echo $pp; ?> 条</option>
<?php } ?>
						</select>
					</div>
					<div>
						<div style="height:32px; line-height:32px; font-size:13px; color:#3c4858;">
							<label><input type="checkbox" name="only_text" value="1"<?php echo $f_text ? ' checked' : ''; ?>> 只看文本正文</label>
						</div>
					</div>
					<div style="display:flex; gap:8px;">
						<button class="btn btn-primary" type="submit" style="font-size:12.5px; padding:5px 16px;">查询</button>
						<a class="btn" href="sms.php" style="font-size:12.5px; padding:5px 16px;">重置</a>
					</div>
				</div>
				<div class="sms-tip">
					时间按北京时间显示；日期范围按「起始日期 00:00 至结束日期 24:00」算。只保留最近 30 天的记录，回执不记。
				</div>
			</form>
		</div>

		<div class="sms-stat">
			<span>共 <span class="n"><?php echo $total; ?></span> 条</span>
<?php if ($total > 0) { ?>
			<span>· 当前第 <?php echo ($offset + 1); ?>–<?php echo min($offset + $per_page, $total); ?> 条</span>
<?php } ?>
<?php if ($has_filter) { ?>
			<span>· 已应用筛选</span>
<?php } ?>
			<span style="margin-left:auto;">数据表 v_pbx_sms · 也可以用 API 查：<code>GET /api/v1/sms</code></span>
		</div>

		<!-- 列表 -->
		<div style="overflow-x:auto;">
		<table class="sms-tab">
			<thead>
				<tr>
					<th style="width:160px;">时间（北京）</th>
					<th style="width:110px;">主叫</th>
					<th style="width:110px;">被叫</th>
					<th style="width:90px;">类型</th>
					<th style="width:70px; text-align:right;">字节</th>
					<th>正文</th>
				</tr>
			</thead>
			<tbody>
<?php if (!$rows) { ?>
				<tr><td colspan="6" style="text-align:center; color:#98a4b3; padding:28px; font-size:12.5px; white-space:normal;">
<?php if ($has_filter) { ?>
					没有符合条件的记录。换个日期或关键词试试，或者点「重置」。
<?php } else { ?>
					还没有短信记录。经过本机 PBX 的短信会在收到 / 发出后出现在这里。
<?php } ?>
				</td></tr>
<?php } ?>
<?php foreach ($rows as $r) {
	$ct = (string) ($r['content_type'] ?? '');
	$is_text = ($ct === '' || strpos($ct, 'text/') === 0);
	$recorded = !empty($r['recorded']);
	$body_txt = (string) ($r['body'] ?? '');
	$from = (string) ($r['from_number'] ?? '');
	$to   = (string) ($r['to_number'] ?? '');
	$bytes = $r['body_bytes'] ?? null;
?>
				<tr>
					<td class="time"><?php echo htmlspecialchars((string) ($r['created_local'] ?? '')); ?></td>
					<td class="num"><?php echo htmlspecialchars($from !== '' ? $from : '—'); ?></td>
					<td class="num"><?php echo htmlspecialchars($to !== '' ? $to : '—'); ?></td>
					<td>
<?php if ($is_text) { ?>
						<span class="sms-chip on">文本</span>
<?php } else { ?>
						<span class="sms-chip gray" title="<?php echo htmlspecialchars($ct); ?>">非文本</span>
<?php } ?>
					</td>
					<td class="bytes"><?php echo $bytes !== null && $bytes !== '' ? (int) $bytes : '—'; ?></td>
					<td class="body">
<?php if ($recorded && $body_txt !== '') { ?>
						<?php echo nl2br(htmlspecialchars($body_txt)); ?>
<?php } elseif ($recorded) { ?>
						<span class="note">（空正文）</span>
<?php } else { ?>
						<span class="note">（非文本消息，未记录正文）</span>
<?php } ?>
<?php if (!$is_text && $ct !== '') { ?>
						<span class="rawtype"><?php echo htmlspecialchars($ct); ?></span>
<?php } ?>
					</td>
				</tr>
<?php } ?>
			</tbody>
		</table>
		</div>

<?php if ($pages > 1) {
	$start = max(1, $page - 2);
	$end = min($pages, $page + 2);
?>
		<div class="sms-pager">
			<span>第 <?php echo $page; ?> / <?php echo $pages; ?> 页</span>
<?php if ($page > 1) { ?>
			<a href="<?php echo htmlspecialchars($page_url($page - 1)); ?>">上一页</a>
<?php } else { ?>
			<span class="off">上一页</span>
<?php } ?>
<?php if ($start > 1) { ?>
			<a href="<?php echo htmlspecialchars($page_url(1)); ?>">1</a>
<?php if ($start > 2) { ?><span class="dot">…</span><?php } ?>
<?php } ?>
<?php for ($p = $start; $p <= $end; $p++) {
	if ($p === $page) { ?>
			<span class="cur"><?php echo $p; ?></span>
<?php } else { ?>
			<a href="<?php echo htmlspecialchars($page_url($p)); ?>"><?php echo $p; ?></a>
<?php }
} ?>
<?php if ($end < $pages) { ?>
<?php if ($end < $pages - 1) { ?><span class="dot">…</span><?php } ?>
			<a href="<?php echo htmlspecialchars($page_url($pages)); ?>"><?php echo $pages; ?></a>
<?php } ?>
<?php if ($page < $pages) { ?>
			<a href="<?php echo htmlspecialchars($page_url($page + 1)); ?>">下一页</a>
<?php } else { ?>
			<span class="off">下一页</span>
<?php } ?>
		</div>
<?php } ?>

		<div class="sms-tip" style="margin-top:14px;">
			说明：主叫是发短信的号码，被叫是收短信的号码（分机号或外部手机号）。数据来自 FreeSWITCH 的短信日志，由 chatplan 在每条 MESSAGE 上记一行，同一份数据也是 <code>GET /api/v1/sms</code> 返回的内容。
		</div>

	</div>
</div>

<?php require_once "resources/footer.php"; ?>