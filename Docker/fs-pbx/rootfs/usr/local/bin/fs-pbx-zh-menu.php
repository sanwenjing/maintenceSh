<?php
/**
 * 给 FusionPBX 补简体中文菜单。
 *
 * 上游的翻译只覆盖了界面文案（各 app 的 app_languages.php，zh-cn 覆盖完整），
 * 但侧边栏菜单标题来自 app_menu.php 的 $apps[$x]['menu'][$y]['title']，
 * 56 个 app_menu.php 里一个 zh-cn 都没有 —— 所以菜单永远是英文。
 *
 * 这里在构建期给每个菜单标题在 en-us 行后面补一条 zh-cn，
 * 不新增文件、不改上游代码结构，升级 FusionPBX 时只需重跑本脚本。
 */

$map = [
	'Access Controls'        => '访问控制',
	'Account Profile'        => '账户资料',
	'Accounts'               => '账户',
	'Active Call Center'     => '呼叫中心动态',
	'Active Calls'           => '活动通话',
	'Active Conferences'     => '进行中的会议',
	'Active Queues'          => '活动队列',
	'Advanced'               => '高级',
	'Agent Status'           => '坐席状态',
	'Applications'           => '应用',
	'Bridges'                => '桥接',
	'CDR Statistics'         => '通话统计',
	'Call Block'             => '号码拦截',
	'Call Broadcast'         => '语音群呼',
	'Call Centers'           => '呼叫中心',
	'Call Detail Records'    => '通话记录',
	'Call Flows'             => '呼叫流程',
	'Call Forward'           => '呼叫转移',
	'Call Recordings'        => '通话录音',
	'Click to Call'          => '点击呼叫',
	'Conference Centers'     => '会议中心',
	'Conference Controls'    => '会议控制',
	'Conference Profiles'    => '会议模板',
	'Conference Rooms'       => '会议室',
	'Conferences'            => '会议',
	'Contacts'               => '联系人',
	'Dashboard'              => '控制面板',
	'Databases'              => '数据库',
	'Default Settings'       => '默认设置',
	'Destination Map'        => '目标总览',
	'Destination Summary'    => '目标汇总',
	'Destinations'           => '目标',
	'Devices'                => '话机',
	'Dialplan'               => '拨号方案',
	'Dialplan Manager'       => '拨号方案管理',
	'Domain Settings'        => '域设置',
	'Domains'                => '域',
	'Email Queue'            => '邮件队列',
	'Email Templates'        => '邮件模板',
	'Emergency Logs'         => '紧急呼叫记录',
	'Event Guard'            => '注册防护',
	'Extension Summary'      => '分机汇总',
	'Extensions'             => '分机',
	'FAX Queue'              => '传真队列',
	'Fax Server'             => '传真服务器',
	'Feature Codes'          => '功能码',
	'Follow Me'              => '跟随我',
	'Gateways'               => '网关（外线）',
	'Group Manager'          => '群组管理',
	'Home'                   => '首页',
	'IVR Menus'              => 'IVR 语音菜单',
	'Inbound Routes'         => '呼入路由',
	'Log Viewer'             => '日志查看',
	'Login'                  => '登录',
	'Logout'                 => '退出登录',
	'Menu Manager'           => '菜单管理',
	'Modules'                => '模块',
	'Music on Hold'          => '等待音乐',
	'Notifications'          => '通知',
	'Number Translations'    => '号码改写',
	'Operator Panel'         => '话务台',
	'Outbound Routes'        => '呼出路由',
	'PIN Numbers'            => 'PIN 码',
	'Phrases'                => '语音短语',
	'Provision'              => '话机自动配置',
	'Queues'                 => '队列',
	'Recordings'             => '录音',
	'Registrations'          => '注册状态',
	'Ring Groups'            => '响铃组',
	'Ring Group Forward'     => '响铃组转移',
	'SIP Profiles'           => 'SIP 配置组',
	'SIP Status'             => 'SIP 状态',
	'Status'                 => '状态',
	'Streams'                => '音频流',
	'System Status'          => '系统状态',
	'Time Conditions'        => '时间条件',
	'Transactions'           => '数据库变更记录',
	'Upgrade'                => '升级',
	'User Logs'              => '用户日志',
	'Users'                  => '用户',
	'Variables'              => '变量',
	'Voicemail'              => '语音信箱',
	// 以下是仪表盘小部件标题
	'Call Center Agents'     => '呼叫中心坐席',
	'Caller ID'              => '主叫号码',
	'Device Keys'            => '话机按键',
	'Domain Limits'          => '域配额',
	'Missed Calls'           => '未接来电',
	'New Messages'           => '新消息',
	'Recent Calls'           => '最近通话',
	'Switch Status'          => '交换机状态',
	'System Counts'          => '系统计数',
	'System CPU Status'      => '系统 CPU 状态',
];

$patched = 0;
$files   = array_merge(
	glob('/var/www/fusionpbx/app/*/app_menu.php'),
	glob('/var/www/fusionpbx/core/*/app_menu.php')
);

foreach ($files as $file) {
	$before = file_get_contents($file);
	if ($before === false) { continue; }

	// 逐行处理：上游有些 app_menu.php 自带一条机翻的 zh-cn（Advanced→先进的），
	// 而且它未必紧挨着 en-us 那行（中间夹着几十种语言）。
	// 所以按“块”处理：从 en-us 行往后找到本块的 zh-cn 行就改值，
	// 整块都没有才插入 —— 否则我们补的行会被后面的机翻行盖掉。
	$lines  = explode("\n", $before);
	$result = [];
	$count  = count($lines);
	$i      = 0;
	while ($i < $count) {
		$line = $lines[$i];

		if (!preg_match("/^([ \t]*)\\\$apps\[\\\$x\]\['menu'\]\[\\\$y\]\['title'\]\['en-us'\] = \"([^\"]*)\";[ \t]*$/", $line, $m)) {
			$result[] = $line;
			$i++;
			continue;
		}

		$indent = $m[1];
		$en     = $m[2];
		$want   = isset($map[$en])
			? $indent . "\$apps[\$x]['menu'][\$y]['title']['zh-cn'] = \"" . $map[$en] . "\";"
			: null;

		// 找本块结束位置（块以 ['menu'][$y]['uuid'] 行收尾）
		$end = $i + 1;
		while ($end < $count && !preg_match("/\['menu'\]\[\\\$y\]\['uuid'\]/", $lines[$end])) {
			$end++;
		}

		$zhIdx = [];
		for ($j = $i + 1; $j < $end; $j++) {
			if (preg_match("/^[ \t]*\\\$apps\[\\\$x\]\['menu'\]\[\\\$y\]\['title'\]\['zh-cn'\] = \"[^\"]*\";[ \t]*$/", $lines[$j])) {
				$zhIdx[] = $j;
			}
		}
		$first = $zhIdx ? $zhIdx[0] : -1;

		$result[] = $line;
		// 本块没有 zh-cn 行：紧跟 en-us 补一条
		if ($first < 0 && $want !== null) {
			$result[] = $want;
		}

		for ($j = $i + 1; $j < $end; $j++) {
			if ($j === $first && $want !== null) {
				$result[] = $want;          // 已有 zh-cn 行：改值（无论它排在第几行）
			} elseif (in_array($j, $zhIdx, true)) {
				continue;                   // 重复的 zh-cn 行丢掉，避免旧机翻盖住新译文
			} else {
				$result[] = $lines[$j];
			}
		}
		$i = $end;
	}

	$after = implode("\n", $result);
	if ($after !== $before) {
		file_put_contents($file, $after);
		$patched++;
	}
}

echo "zh-menu: " . $patched . " / " . count($files) . " 个 app_menu.php 已补中文\n";

/**
 * --db 模式：修数据库里的中文菜单标题。
 *
 * app_menu.php 只在首次安装时导入 v_menu_items / v_menu_languages，
 * 之后菜单都从数据库读。上游那 80 条 zh-cn 译文是机翻的 ——
 * Home→家、Login→伐木、Advanced→先进的、Call Block→呼叫块、Bridges→桥梁，
 * 读起来比英文还费解。这里用电信行业习惯用语覆盖一遍。
 * 幂等：每次启动跑一遍没有副作用。
 */
if (in_array('--db', $argv ?? [], true)) {
	$dsn = 'host=' . (getenv('FPBX_DB_HOST') ?: '127.0.0.1')
	     . ' dbname=' . (getenv('FPBX_DB_NAME') ?: 'fusionpbx')
	     . ' user=' . (getenv('FPBX_DB_USER') ?: 'fusionpbx')
	     . ' password=' . (getenv('FPBX_DB_PASS') ?: 'fpbx_local_only');
	$conn = @pg_connect($dsn);
	if (!$conn) {
		echo "zh-db: 数据库连不上，跳过\n";
		exit(0);
	}

	$rows = 0;
	foreach ($map as $en => $zh) {
		$e = pg_escape_string($conn, $en);
		$z = pg_escape_string($conn, $zh);
		$sql = "UPDATE v_menu_languages SET menu_item_title = '$z'"
		     . " WHERE menu_language = 'zh-cn'"
		     . " AND menu_item_uuid IN (SELECT menu_item_uuid FROM v_menu_items WHERE menu_item_title = '$e')";
		$res = @pg_query($conn, $sql);
		if ($res) { $rows += pg_affected_rows($res); }
	}
	echo "zh-db: 菜单标题修正 $rows 条\n";

	// 仪表盘小部件标题（表不一定存在，存在才改）
	$has = @pg_query($conn, "SELECT 1 FROM information_schema.tables WHERE table_name = 'v_dashboard_widgets'");
	if ($has && pg_num_rows($has) > 0) {
		$wrows = 0;
		foreach ($map as $en => $zh) {
			$e = pg_escape_string($conn, $en);
			$z = pg_escape_string($conn, $zh);
			$res = @pg_query($conn, "UPDATE v_dashboard_widgets SET widget_name = '$z' WHERE widget_name = '$e'");
			if ($res) { $wrows += pg_affected_rows($res); }
		}
		echo "zh-db: 小部件标题修正 $wrows 条\n";
	}

	// 语言只留中文和英文：其余 155 种在面板下拉框里纯属噪音
	$dl = @pg_query($conn, "DELETE FROM v_menu_languages WHERE menu_language NOT IN ('zh-cn','en-us')");
	$dv = @pg_query($conn, "DELETE FROM v_languages WHERE code NOT IN ('zh-cn','en-us')");
	echo "zh-db: 语言精简，菜单语言行删 " . ($dl ? pg_affected_rows($dl) : 0)
	   . " 条，语言表删 " . ($dv ? pg_affected_rows($dv) : 0) . " 条\n";

	// 保留天数：写进面板默认设置，让「默认设置」页显示的数字和清理任务保持一致，
	// 两边都是环境变量说了算（改 -e 就同时改这两处）。
	$keep = [
		['call_recordings', 'filesystem_retention_days', getenv('FPBX_KEEP_RECORDINGS_DAYS') ?: '30'],
		['cdr',             'database_retention_days',   getenv('FPBX_KEEP_CDR_DAYS') ?: '30'],
	];
	foreach ($keep as $k) {
		$cat = pg_escape_string($conn, $k[0]);
		$sub = pg_escape_string($conn, $k[1]);
		$val = pg_escape_string($conn, $k[2]);
		@pg_query($conn, "UPDATE v_default_settings SET default_setting_value = '$val'"
			. " WHERE default_setting_category = '$cat' AND default_setting_subcategory = '$sub'");
	}
	echo "zh-db: 保留天数已同步（录音 " . $keep[0][2] . " 天 / CDR " . $keep[1][2] . " 天）\n";

	pg_close($conn);
}
