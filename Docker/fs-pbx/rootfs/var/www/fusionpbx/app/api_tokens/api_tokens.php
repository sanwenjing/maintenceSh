<?php
/*
	API 令牌管理（fs-pbx 本机扩展，不属于上游 FusionPBX）

	管理 pbxapi 的访问令牌：查看 / 新建 / 吊销 / 批量删除。
	数据与命令行 `pbxapi token new` 指向同一个 tokens.json，两边看到的是同一份。
	令牌明文只在生成那一刻显示一次，服务端只存 sha256。

	状态与动作的语义：
	  active   可用
	  revoked  已吊销：钥匙立刻作废（调用全 401），但记录保留，用于事后查账
	  expired  已过期：时间到了，记录同样保留
	  吊销 ≠ 删除。删除只对已吊销的记录开放，防止误删还在用的钥匙。
*/

require_once dirname(__DIR__, 2) . "/resources/require.php";
require_once "resources/check_auth.php";

// 权限：api_token_manage 由启动脚本插入；新权限要重新登录才进 session，
// 所以这里对 superadmin 直接放行，避免刚装好就被挡在门外。
$is_admin = permission_exists('api_token_manage')
	|| in_array('superadmin', (array) ($_SESSION['groups'] ?? []), true)
	|| (($_SESSION['user']['user_level'] ?? '') === 'superadmin');
if (!$is_admin) {
	echo "access denied";
	exit;
}

$token_file = '/var/www/pbxapi/data/tokens.json';
$lock_file  = '/var/www/pbxapi/data/tokens.lock';

/** 读 tokens.json（共享锁） */
function tok_read(string $f): array {
	$empty = ['tokens' => []];
	if (!is_file($f)) {
		return $empty;
	}
	$fp = @fopen($f, 'r');
	if (!$fp) {
		return $empty;
	}
	flock($fp, LOCK_SH);
	$raw = stream_get_contents($fp);
	flock($fp, LOCK_UN);
	fclose($fp);
	$d = json_decode((string) $raw, true);
	if (!is_array($d) || !isset($d['tokens']) || !is_array($d['tokens'])) {
		return $empty;
	}
	return $d;
}

/** 原子写回：临时文件 + rename，避免 API 读到半截 */
function tok_write(string $f, array $d): bool {
	$tmp = $f . '.tmp.' . getmypid();
	$fp  = @fopen($tmp, 'w');
	if (!$fp) {
		return false;
	}
	fwrite($fp, json_encode($d, JSON_PRETTY_PRINT | JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES));
	fflush($fp);
	fclose($fp);
	@chmod($tmp, 0660);
	@chown($tmp, 'nginx');
	@chgrp($tmp, 'nginx');
	if (!@rename($tmp, $f)) {
		@unlink($tmp);
		return false;
	}
	return true;
}

/** 一把令牌的当前状态：revoked / expired / active */
function tok_state(array $t, int $now): string {
	$st = (string) ($t['status'] ?? '');
	if ($st === 'revoked') {
		return 'revoked';
	}
	$dead = max((int) ($t['expires'] ?? 0), (int) ($t['grace_until'] ?? 0));
	return ($now >= $dead) ? 'expired' : 'active';
}

$msg = '';
$msg_type = 'positive';

// 视图参数：状态筛选 + 分页。POST 后跳回同一视图。
$st = (string) ($_POST['st'] ?? $_GET['st'] ?? 'active');
if (!in_array($st, ['active', 'revoked', 'expired', 'all'], true)) {
	$st = 'active';
}
$per_page = 20;
$page = max(1, (int) ($_POST['page'] ?? $_GET['page'] ?? 1));
$back = 'api_tokens.php?st=' . urlencode($st) . '&page=' . $page;

// 新建成功后经 session 传一次明文，避免刷新重复提交
$new_plain = '';
$new_name  = '';
if (!empty($_SESSION['api_token_new'])) {
	$new_plain = (string) ($_SESSION['api_token_new']['plain'] ?? '');
	$new_name  = (string) ($_SESSION['api_token_new']['name'] ?? '');
	unset($_SESSION['api_token_new']);
}

// ---- 处理提交 ----
if ($_SERVER['REQUEST_METHOD'] === 'POST') {
	$action = $_POST['action'] ?? '';
	$lock = @fopen($lock_file, 'c');
	if ($lock) {
		flock($lock, LOCK_EX);
	}

	$d = tok_read($token_file);

	/** 收集并清洗 id 列表 */
	$ids = [];
	foreach ((array) ($_POST['ids'] ?? []) as $v) {
		$v = trim((string) $v);
		if ($v !== '' && preg_match('/^t_[A-Za-z0-9_-]{1,40}$/', $v)) {
			$ids[] = $v;
		}
	}
	$ids = array_values(array_unique($ids));

	if ($action === 'create') {
		// 二次校验当前登录密码：防别人趁你离开电脑顺手点
		$pw = (string) ($_POST['cur_pass'] ?? '');
		$sql = "select password, salt from v_users where username = :username limit 1";
		$row = $database->select($sql, ['username' => $_SESSION['username'] ?? ''], 'row');
		// FusionPBX 登录成功后会把老 md5 密码升级成 crypt/Argon2，两种格式都要认
		$pw_ok = false;
		if (!empty($row) && $pw !== '') {
			$hash = (string) $row['password'];
			if (substr($hash, 0, 1) === '$') {
				$pw_ok = (crypt($pw, $hash) === $hash) || password_verify($pw, $hash);
			} else {
				$pw_ok = hash_equals($hash, md5((string) $row['salt'] . $pw));
			}
		}
		if (!$pw_ok) {
			$msg = '当前登录密码不正确，未生成令牌';
			$msg_type = 'negative';
		} else {
			$name  = trim((string) ($_POST['name'] ?? ''));
			$scope = array_values(array_intersect(
				array_map('trim', (array) ($_POST['scope'] ?? [])),
				['read', 'write', 'admin']
			));
			$days = (int) ($_POST['days'] ?? 90);
			if ($name === '') {
				$name = 'unnamed';
			}
			if (!$scope) {
				$scope = ['read'];
			}
			if ($days < 1) {
				$days = 90;
			}
			if ($days > 3650) {
				$days = 3650;
			}

			$plain = rtrim(strtr(base64_encode(random_bytes(32)), '+/', '-_'), '=');
			$now   = time();
			$d['tokens'][] = [
				'id'          => 't_' . substr(bin2hex(random_bytes(4)), 0, 8),
				'name'        => $name,
				'hash'        => hash('sha256', $plain),
				'scope'       => $scope,
				'created'     => $now,
				'expires'     => $now + $days * 86400,
				'grace_until' => 0,
				'last_used'   => 0,
				'last_ip'     => '',
				'status'      => 'active',
			];

			if (tok_write($token_file, $d)) {
				$_SESSION['api_token_new'] = ['plain' => $plain, 'name' => $name];
				if ($lock) {
					flock($lock, LOCK_UN);
					fclose($lock);
				}
				header('Location: api_tokens.php?created=1&st=active&page=1');
				exit;
			}
			$msg = '写入 tokens.json 失败，请检查 /var/www/pbxapi/data 的权限';
			$msg_type = 'negative';
		}
	} elseif ($action === 'revoke') {
		$id  = (string) ($_POST['id'] ?? '');
		$hit = false;
		foreach ($d['tokens'] as &$t) {
			if (($t['id'] ?? '') === $id) {
				$t['status'] = 'revoked';
				$hit = true;
			}
		}
		unset($t);
		if ($hit && tok_write($token_file, $d)) {
			$msg = '已吊销 ' . $id . '（立即生效）';
		} else {
			$msg = '吊销失败，或找不到该令牌';
			$msg_type = 'negative';
		}
	} elseif ($action === 'batch_revoke') {
		if (!$ids) {
			$msg = '没有选中任何令牌';
			$msg_type = 'negative';
		} else {
			$hit = 0;
			$now_ts = time();
			foreach ($d['tokens'] as &$t) {
				if (in_array((string) ($t['id'] ?? ''), $ids, true) && tok_state($t, $now_ts) === 'active') {
					$t['status'] = 'revoked';
					$hit++;
				}
			}
			unset($t);
			if ($hit > 0 && tok_write($token_file, $d)) {
				$msg = '已吊销 ' . $hit . ' 把令牌（立即生效）';
			} else {
				$msg = '没有可吊销的令牌（选中的可能已吊销或已过期）';
				$msg_type = 'negative';
			}
		}
	} elseif ($action === 'batch_delete') {
		// 删除只对已吊销的记录开放：误点全选时最多作废，不会连记录一起蒸发
		if (!$ids) {
			$msg = '没有选中任何令牌';
			$msg_type = 'negative';
		} else {
			$gone = 0;
			$skip = 0;
			$now_ts = time();
			$keep = [];
			foreach ($d['tokens'] as $t) {
				$tid = (string) ($t['id'] ?? '');
				if (in_array($tid, $ids, true)) {
					$ts = tok_state($t, $now_ts);
					// 已吊销 / 已过期 都可以清掉；还在有效期内的必须先吊销
					if ($ts === 'revoked' || $ts === 'expired') {
						$gone++;
						continue;
					}
					$skip++;
				}
				$keep[] = $t;
			}
			if ($gone > 0) {
				$d['tokens'] = $keep;
				if (tok_write($token_file, $d)) {
					$msg = '已删除 ' . $gone . ' 条记录';
					if ($skip > 0) {
						$msg .= '；另有 ' . $skip . ' 条仍在有效期内，需先吊销再删除';
					}
				} else {
					$msg = '写入 tokens.json 失败，未删除';
					$msg_type = 'negative';
				}
			} else {
				$msg = '没有可删除的记录：只有已吊销或已过期的才能删除，仍在有效期内的请先吊销';
				$msg_type = 'negative';
			}
		}
	}

	if ($lock) {
		flock($lock, LOCK_UN);
		fclose($lock);
	}
	// 处理完跳回原视图，避免刷新重复提交
	if ($msg_type === 'positive' && $action !== 'create') {
		header('Location: ' . $back . '&msg=' . urlencode($msg));
		exit;
	}
}

$now = time();

// ---- 列表：先算状态，再筛选，再分页 ----
$all = tok_read($token_file)['tokens'];
usort($all, function (array $a, array $b): int {
	$sa = (($a['status'] ?? '') === 'active') ? 0 : 1;
	$sb = (($b['status'] ?? '') === 'active') ? 0 : 1;
	if ($sa !== $sb) {
		return $sa - $sb;
	}
	return ((int) ($b['created'] ?? 0)) <=> ((int) ($a['created'] ?? 0));
});

$counts = ['active' => 0, 'revoked' => 0, 'expired' => 0, 'all' => 0];
$filtered = [];
foreach ($all as $t) {
	$s = tok_state($t, $now);
	$counts[$s] = ($counts[$s] ?? 0) + 1;
	$counts['all']++;
	if ($st === 'all' || $s === $st) {
		$filtered[] = $t;
	}
}
$total = count($filtered);
$pages = max(1, (int) ceil($total / $per_page));
if ($page > $pages) {
	$page = $pages;
}
$rows = array_slice($filtered, ($page - 1) * $per_page, $per_page);

$host = $_SERVER['HTTP_HOST'] ?? '本机:8060';
$api_base = 'http://' . $host . '/api/v1';
$st_labels = ['active' => '有效', 'revoked' => '已吊销', 'expired' => '已过期', 'all' => '全部'];

$document['title'] = 'API 令牌';

// 版本和接口同一个来源：/etc/pbx-build.json。页面自己算一套，迟早和 ping 对不上。
$__build = json_decode((string) @file_get_contents('/etc/pbx-build.json'), true);
if (!is_array($__build)) {
	$__build = [];
}
$__v_api   = htmlspecialchars((string) ($__build['api_version'] ?? '?'));
$__v_image = htmlspecialchars((string) ($__build['image_version'] ?? '?'));
$__v_commit = htmlspecialchars((string) ($__build['image_commit'] ?? ''));
$__v_fs    = htmlspecialchars((string) ($__build['freeswitch_version'] ?? '?'));
$__v_fpbx  = htmlspecialchars((string) ($__build['fusionpbx_version'] ?? '?'));
require_once "resources/header.php";
?>

<style>
	/* 与站点风格对齐：白卡 + 1px 浅边 + 6px 圆角 + 极淡投影，强调色只用一个蓝 */
	.tok-card .card-header h3 { font-size:19px; font-weight:600; color:#26313f; margin:0; }
	.tok-card .card-header .hint { font-size:12.5px; color:#7d8896; }

	.tok-box { background:#fff; border:1px solid #e5e9ef; border-radius:6px;
	           padding:14px 16px; margin-bottom:14px; box-shadow:0 1px 3px rgba(28,48,76,.05); }
	.tok-box .tok-title { font-size:14px; font-weight:600; color:#26313f; margin-bottom:12px; }
	.tok-box label.fl { display:block; font-size:12px; color:#7d8896; margin-bottom:4px; }
	.tok-box input[type=text], .tok-box input[type=password], .tok-box select {
		height:32px; font-size:13px; border:1px solid #d3dae3; border-radius:6px; margin:0; }
	.tok-box input[type=text]:focus, .tok-box input[type=password]:focus { border-color:#2d7ff9;
		box-shadow:0 0 0 2px rgba(45,127,249,.12); outline:none; }
	.tok-tip { font-size:12px; color:#7d8896; margin-top:8px; line-height:1.7; }

	.tok-tabs { display:flex; gap:6px; margin:0 0 12px; flex-wrap:wrap; }
	.tok-tabs a { display:inline-block; padding:5px 12px; font-size:12.5px; border-radius:10px;
	              border:1px solid #e5e9ef; background:#fff; color:#3c4858; text-decoration:none; }
	.tok-tabs a:hover { background:#f5f8fd; text-decoration:none; }
	.tok-tabs a.on { background:#2d7ff9; border-color:#2d7ff9; color:#fff; font-weight:600; }
	.tok-tabs a .c { opacity:.75; margin-left:4px; }

	.tok-bar { display:none; align-items:center; gap:10px; padding:8px 12px; margin-bottom:10px;
	           background:#eef4ff; border:1px solid #d6e4ff; border-radius:6px; font-size:12.5px; color:#26313f; }
	.tok-bar .n { font-weight:600; color:#2d7ff9; }

	table.tok-tab { width:100%; min-width:860px; margin:0; background:#fff;
	                border:1px solid #e5e9ef; border-radius:6px; border-collapse:separate; border-spacing:0; }
	table.tok-tab th { background:#f6f8fb; color:#3c4858; font-size:12.5px; font-weight:600;
	                   padding:9px 10px; border-bottom:1px solid #e6ebf1; text-align:left; white-space:nowrap; }
	table.tok-tab td { font-size:13px; color:#3c4858; padding:9px 10px;
	                   border-bottom:1px solid #f0f3f7; vertical-align:middle; white-space:nowrap; }
	table.tok-tab tbody tr:last-child td { border-bottom:0; }
	table.tok-tab tbody tr:hover td { background:#f9fbff; }
	table.tok-tab td.name strong { font-size:13px; color:#26313f; }
	table.tok-tab td.name .id { font-family:Consolas, "Courier New", monospace;
	                            font-size:11.5px; color:#98a4b3; letter-spacing:.3px; }
	table.tok-tab td.mono { font-family:Consolas, "Courier New", monospace; font-size:11.5px; color:#8a95a3; }
	table.tok-tab td.dim { color:#7d8896; }
	table.tok-tab tr.dead td { background:#fbfcfd; }
	table.tok-tab tr.dead td.name strong { color:#8a95a3; }

	.tok-chip { display:inline-block; padding:1px 8px; border-radius:10px; font-size:11.5px;
	            line-height:18px; border:1px solid; white-space:nowrap; }
	.tok-chip.on  { color:#2f9e44; background:#eaf7ee; border-color:#c6e8cf; }
	.tok-chip.off { color:#c0392b; background:#fdecea; border-color:#f5c9c3; }
	.tok-chip.gray{ color:#6b7b90; background:#f2f4f7; border-color:#e2e7ee; }
	.tok-chip.warn{ color:#a06a00; background:#fff8e6; border-color:#f0dcae; }

	.tok-plain-box { font-family:Consolas, Monaco, monospace; font-size:13px; word-break:break-all;
	                 background:#fff; border:1px dashed #67c23a; padding:10px 12px; border-radius:6px; }
	.tok-pager { display:flex; align-items:center; gap:8px; justify-content:flex-end;
	             margin-top:12px; font-size:12.5px; color:#5a6b7f; }
	.tok-pager a, .tok-pager span.cur { display:inline-block; min-width:28px; text-align:center;
	             padding:3px 8px; border-radius:3px; border:1px solid #e5e9ef; background:#fff;
	             color:#3c4858; text-decoration:none; }
	.tok-pager span.cur { background:#2d7ff9; border-color:#2d7ff9; color:#fff; font-weight:600; }
	.tok-pager a:hover { background:#f5f8fd; text-decoration:none; }

	.tok-help h4 { font-size:14px; font-weight:600; color:#26313f; margin:18px 0 8px; }
	.tok-help p, .tok-help li { font-size:13px; color:#3c4858; line-height:1.8; }
	.tok-help pre { background:#f6f8fb; border:1px solid #e6ebf1; padding:10px 12px; border-radius:6px;
	                font-size:12px; line-height:1.6; overflow:auto; }
	.tok-help code { background:#f2f5f9; padding:1px 5px; border-radius:3px; font-size:12px; }
</style>

<div class="card tok-card">
	<div class="card-header">
		<h3>API 令牌
			<span class="hint" style="font-weight:400; font-size:12px; margin-left:8px;">API <?php echo $__v_api; ?> · 镜像 <?php echo $__v_image; ?><?php echo $__v_commit !== '' ? ' (' . $__v_commit . ')' : ''; ?> · FreeSWITCH <?php echo $__v_fs; ?> / FusionPBX <?php echo $__v_fpbx; ?></span>
		</h3>
		<span class="hint" style="margin-left:10px;">管外部系统访问本机的钥匙：每个接入方一把，可单独吊销</span>
	</div>
	<div class="card-body">

<?php if ($msg !== '') { ?>
		<div class="alert alert-<?php echo $msg_type === 'negative' ? 'error' : 'success'; ?>"><?php echo htmlspecialchars($msg); ?></div>
<?php } ?>
<?php if (isset($_GET['msg']) && $msg === '') { ?>
		<div class="alert alert-success"><?php echo htmlspecialchars((string) $_GET['msg']); ?></div>
<?php } ?>

<?php if ($new_plain !== '') { ?>
		<div class="alert alert-success">
			<strong>已生成「<?php echo htmlspecialchars($new_name); ?>」，明文只显示这一次：</strong>
			<div class="tok-plain-box" style="margin-top:8px; display:flex; align-items:center; gap:10px;">
				<span id="tok_plain_text" style="flex:1;"><?php echo htmlspecialchars($new_plain); ?></span>
				<button class="btn btn-small" onclick="tokCopy()">复制</button>
			</div>
			<div class="hint" style="margin-top:6px;">现在复制走。关掉这页就只剩哈希，找不回来了；丢了就再生成一把，然后把旧的吊销。</div>
		</div>
		<script>
		function tokCopy() {
			var t = document.getElementById('tok_plain_text').innerText;
			if (navigator.clipboard && navigator.clipboard.writeText) {
				navigator.clipboard.writeText(t).then(function(){ alert('已复制'); });
			} else {
				var ta = document.createElement('textarea');
				ta.value = t; document.body.appendChild(ta); ta.select();
				try { document.execCommand('copy'); alert('已复制'); } catch (e) { alert('复制失败，请手动选中'); }
				document.body.removeChild(ta);
			}
		}
		</script>
<?php } ?>

		<!-- 新建 -->
		<div class="tok-box">
			<form method="post" action="api_tokens.php" autocomplete="off" style="margin:0;">
				<input type="hidden" name="action" value="create">
				<div class="tok-title">新建令牌</div>
				<div style="display:flex; flex-wrap:wrap; gap:14px; align-items:flex-end;">
					<div>
						<label class="fl">名称</label>
						<input type="text" name="name" value="" placeholder="例如 财务系统 / 400 对接" style="width:220px;">
					</div>
					<div>
						<label class="fl">权限</label>
						<div style="height:32px; line-height:32px; font-size:13px; color:#3c4858;">
							<label style="margin-right:12px;"><input type="checkbox" name="scope[]" value="read" checked> 读</label>
							<label style="margin-right:12px;"><input type="checkbox" name="scope[]" value="write"> 写</label>
							<label><input type="checkbox" name="scope[]" value="admin"> 管理</label>
						</div>
					</div>
					<div>
						<label class="fl">有效期</label>
						<select name="days" style="width:130px;">
							<option value="30">30 天</option>
							<option value="90" selected>90 天</option>
							<option value="365">1 年</option>
							<option value="3650">长期（10 年）</option>
						</select>
					</div>
					<div>
						<label class="fl">当前登录密码</label>
						<input type="password" name="cur_pass" value="" required placeholder="确认是你本人" style="width:180px;">
					</div>
					<div>
						<button class="btn btn-success" type="submit" style="font-size:12.5px; padding:5px 16px;">生成</button>
					</div>
				</div>
				<div class="tok-tip">
					权限说明：读 = 查分机 / 话单 / 状态；写 = 增删改分机与路由；管理 = 令牌续期等敏感操作。只给实际需要的。
				</div>
			</form>
		</div>

		<!-- 状态筛选 -->
		<div class="tok-tabs">
<?php foreach (['active', 'revoked', 'expired', 'all'] as $k) {
	$c = (int) ($counts[$k] ?? 0);
?>
			<a class="<?php echo $st === $k ? 'on' : ''; ?>" href="api_tokens.php?st=<?php echo $k; ?>&page=1"><?php echo $st_labels[$k]; ?><span class="c"><?php echo $c; ?></span></a>
<?php } ?>
		</div>

		<!-- 批量操作条 -->
		<div class="tok-bar" id="tok-bar">
			<span>已选 <span class="n" id="tok-n">0</span> 条</span>
			<button class="btn btn-small btn-warning" type="button" onclick="tokAct('batch_revoke')">批量吊销</button>
			<button class="btn btn-small btn-danger" type="button" onclick="tokAct('batch_delete')">批量删除</button>
			<span class="hint" style="margin-left:auto;">删除只对「已吊销」开放</span>
		</div>

		<form method="post" action="api_tokens.php" id="tok-batch" style="margin:0; display:none;">
			<input type="hidden" name="action" value="">
			<input type="hidden" name="st" value="<?php echo htmlspecialchars($st); ?>">
			<input type="hidden" name="page" value="<?php echo (int) $page; ?>">
			<div id="tok-batch-ids"></div>
		</form>

		<!-- 列表 -->
		<div style="overflow-x:auto;">
		<table class="tok-tab">
			<thead>
				<tr>
					<th style="width:34px;"><input type="checkbox" id="tok-all" onclick="tokSelAll(this)"></th>
					<th style="width:170px;">名称</th>
					<th style="width:120px;">权限</th>
					<th style="width:100px;">创建</th>
					<th style="width:100px;">到期</th>
					<th style="width:80px;">剩余</th>
					<th style="width:86px;">状态</th>
					<th>最后调用</th>
					<th style="width:70px;"></th>
				</tr>
			</thead>
			<tbody>
<?php if (!$rows) { ?>
				<tr><td colspan="9" style="text-align:center; color:#98a4b3; padding:28px; font-size:12.5px;">
<?php if ($st === 'all' && $counts['all'] === 0) { ?>
					还没有令牌。本机首次启动会自动建一把 host-main，如果这里为空，直接在上面新建一把。
<?php } else { ?>
					这一分类下没有记录。
<?php } ?>
				</td></tr>
<?php } ?>
<?php foreach ($rows as $t) {
	$s = tok_state($t, $now);
	$dead = max((int) ($t['expires'] ?? 0), (int) ($t['grace_until'] ?? 0));
	$left = (int) floor(($dead - $now) / 86400);
	$last = (int) ($t['last_used'] ?? 0);
	$ip = (string) ($t['last_ip'] ?? '');
	$chip = ['active' => 'on', 'revoked' => 'off', 'expired' => 'gray'][$s] ?? 'gray';
	$stext = ['active' => '有效', 'revoked' => '已吊销', 'expired' => '已过期'][$s] ?? '未知';
?>
				<tr class="<?php echo $s === 'active' ? '' : 'dead'; ?>">
					<td><input type="checkbox" class="tok-cb" value="<?php echo htmlspecialchars((string) ($t['id'] ?? '')); ?>" onclick="tokCount()"></td>
					<td class="name"><strong><?php echo htmlspecialchars((string) ($t['name'] ?? '')); ?></strong><br>
						<span class="id"><?php echo htmlspecialchars((string) ($t['id'] ?? '')); ?></span></td>
					<td class="dim"><?php echo htmlspecialchars(implode(', ', (array) ($t['scope'] ?? []))); ?></td>
					<td class="dim"><?php echo !empty($t['created']) ? date('Y-m-d', (int) $t['created']) : '-'; ?></td>
					<td class="dim"><?php echo !empty($t['expires']) ? date('Y-m-d', (int) $t['expires']) : '-'; ?></td>
					<td>
<?php if ($s === 'active') { ?>
						<span class="<?php echo $left <= 7 ? 'tok-chip warn' : ''; ?>" style="<?php echo $left <= 7 ? '' : 'color:#3c4858;'; ?>"><?php echo $left; ?> 天</span>
<?php } else { ?>
						<span class="dim">—</span>
<?php } ?>
					</td>
					<td><span class="tok-chip <?php echo $chip; ?>"><?php echo $stext; ?></span></td>
					<td class="dim">
<?php if ($last > 0) { ?>
						<?php echo date('Y-m-d H:i', $last); ?><br><span class="mono"><?php echo htmlspecialchars($ip !== '' ? $ip : '—'); ?></span>
<?php } else { ?>
						从未
<?php } ?>
					</td>
					<td>
<?php if ($s === 'active') { ?>
						<form method="post" action="api_tokens.php" style="margin:0;"
						      onsubmit="return confirm('确定吊销「<?php echo htmlspecialchars((string) ($t['name'] ?? ''), ENT_QUOTES); ?>」？\n\n立即生效，用它调接口会全部 401。');">
							<input type="hidden" name="action" value="revoke">
							<input type="hidden" name="st" value="<?php echo htmlspecialchars($st); ?>">
							<input type="hidden" name="page" value="<?php echo (int) $page; ?>">
							<input type="hidden" name="id" value="<?php echo htmlspecialchars((string) ($t['id'] ?? '')); ?>">
							<button class="btn btn-small btn-danger" type="submit" style="font-size:12px; padding:1px 7px;">吊销</button>
						</form>
<?php } elseif ($s === 'revoked' || $s === 'expired') { ?>
						<form method="post" action="api_tokens.php" style="margin:0;"
						      onsubmit="return confirm('删除「<?php echo htmlspecialchars((string) ($t['name'] ?? ''), ENT_QUOTES); ?>」这条记录？\n\n只删记录，不可恢复。');">
							<input type="hidden" name="action" value="batch_delete">
							<input type="hidden" name="st" value="<?php echo htmlspecialchars($st); ?>">
							<input type="hidden" name="page" value="<?php echo (int) $page; ?>">
							<input type="hidden" name="ids[]" value="<?php echo htmlspecialchars((string) ($t['id'] ?? '')); ?>">
							<button class="btn btn-small" type="submit" style="font-size:12px; padding:1px 7px;">删除</button>
						</form>
<?php } ?>
					</td>
				</tr>
<?php } ?>
			</tbody>
		</table>
		</div>

<?php if ($pages > 1) { ?>
		<div class="tok-pager">
			<span>共 <?php echo $total; ?> 条，第 <?php echo $page; ?>/<?php echo $pages; ?> 页</span>
<?php if ($page > 1) { ?>
			<a href="api_tokens.php?st=<?php echo urlencode($st); ?>&page=<?php echo $page - 1; ?>">上一页</a>
<?php } ?>
<?php
	$from = max(1, $page - 3);
	$to = min($pages, $from + 6);
	for ($i = $from; $i <= $to; $i++) {
		if ($i === $page) {
			echo '			<span class="cur">' . $i . '</span>' . "\n";
		} else {
			echo '			<a href="api_tokens.php?st=' . urlencode($st) . '&page=' . $i . '">' . $i . '</a>' . "\n";
		}
	}
?>
<?php if ($page < $pages) { ?>
			<a href="api_tokens.php?st=<?php echo urlencode($st); ?>&page=<?php echo $page + 1; ?>">下一页</a>
<?php } ?>
		</div>
<?php } ?>

<script>
function tokSelAll(cb) {
	var boxes = document.querySelectorAll('.tok-cb');
	for (var i = 0; i < boxes.length; i++) { boxes[i].checked = cb.checked; }
	tokCount();
}
function tokCount() {
	var n = document.querySelectorAll('.tok-cb:checked').length;
	document.getElementById('tok-n').textContent = n;
	document.getElementById('tok-bar').style.display = n ? 'flex' : 'none';
}
function tokAct(act) {
	var boxes = document.querySelectorAll('.tok-cb:checked');
	if (!boxes.length) { return; }
	var ids = [];
	for (var i = 0; i < boxes.length; i++) { ids.push(boxes[i].value); }
	var msg = (act === 'batch_delete')
		? '将删除 ' + ids.length + ' 条记录（未吊销的会被跳过），不可恢复。'
		: '将吊销 ' + ids.length + ' 把令牌，立即生效，用它调接口会全部 401。';
	if (!confirm(msg)) { return; }
	var f = document.getElementById('tok-batch');
	f.querySelector('[name=action]').value = act;
	var box = document.getElementById('tok-batch-ids');
	box.innerHTML = '';
	for (var j = 0; j < ids.length; j++) {
		var h = document.createElement('input');
		h.type = 'hidden'; h.name = 'ids[]'; h.value = ids[j];
		box.appendChild(h);
	}
	f.submit();
}
</script>

		<!-- 帮助 -->
		<div class="tok-help" style="margin-top:24px; padding-top:16px; border-top:1px solid #f0f3f7;">
			<h3 style="margin-top:0; font-size:15px; font-weight:600; color:#26313f;">使用说明</h3>

			<h4>1. 接口地址与鉴权</h4>
			<p>所有接口都在面板同一端口的 <code>/api/v1/</code> 下，请求头带 <code>Authorization: Bearer &lt;令牌&gt;</code>。</p>
			<pre>curl -s -H "Authorization: Bearer 你的令牌" <?php echo htmlspecialchars($api_base); ?>/ping
curl -s -H "Authorization: Bearer 你的令牌" <?php echo htmlspecialchars($api_base); ?>/extensions
curl -s -H "Authorization: Bearer 你的令牌" "<?php echo htmlspecialchars($api_base); ?>/cdr?limit=20"</pre>
			<p class="hint">完整端点清单：浏览器打开 <a href="<?php echo htmlspecialchars($api_base); ?>/help" target="_blank"><?php echo htmlspecialchars($api_base); ?>/help</a>（无需令牌）。</p>

			<h4>2. 吊销和删除的区别</h4>
			<p><strong>吊销</strong>：钥匙立刻作废，再调接口全 401，但记录留着 —— 出了事能查「哪把钥匙、什么时候废的、废之前用过几次」。</p>
			<p><strong>删除</strong>：把这条记录彻底抹掉，只对已吊销和已过期的开放。想删还在用的，得先吊销。</p>

			<h4>3. 令牌丢了怎么办</h4>
			<p>这页再生成一把，把旧的吊销即可。命令行同样能做（应急用，不进面板也能操作）：</p>
			<pre>docker exec fs-pbx pbxapi token list
docker exec fs-pbx pbxapi token new --name 新名字 --scope read,write
docker exec fs-pbx pbxapi token revoke t_xxxxxxxx</pre>

			<h4>4. 安全建议</h4>
			<ul>
				<li>面板是 HTTP 明文，令牌在公网上是裸奔的。有条件就限制接口来源：compose 里加 <code>FPBX_API_ALLOW: 你的出口IP</code>，只认这个来源。</li>
				<li>给每个接入方单独发一把，不要共用。出问题只吊销那一把，不影响别人。</li>
				<li>权限按需给，纯查询的对接不要给 write。</li>
				<li>不再使用的令牌立即吊销，不要留着等它过期。</li>
			</ul>

			<h4>5. 自动续期</h4>
			<p>Host 后台的「PBX 设置」页和它背后的定时任务会自动续期 Host 自己那把（到期前 7 天换新，旧令牌再宽限 7 天）。
			本页生成的令牌不参与自动续期，按你选的有效期走，到期后需要重新生成。</p>
		</div>

	</div>
</div>

<?php require_once "resources/footer.php"; ?>
