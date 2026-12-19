#!/usr/bin/env php
<?php
/**
 * fs-pbx-defaults —— 幂等补齐"镜像默认值"里属于数据库的那部分。
 *
 * 做三件事（每次启动都跑，重复执行无副作用）：
 *   1. 默认设置：新建分机默认"目录可见"。
 *   2. 拨号保护一：拨 1xxx 但号码不存在 → 播「号码有误」并挂断，
 *      不再静默落到语音信箱（以前拨错号会被当成"没人接"直接进信箱）。
 *   3. 拨号保护二：分机存在但未注册 → 播「暂时无法接通」并挂断，
 *      不再把人导进一个注定没人听的信箱。
 *
 * 只改名字带 fs-pbx- 前缀的行，不动面板里用户自己建的规则。
 * 只针对 1xxx 段（现网 1001~1020），不碰 8100 语音助手、480 总机等功能号。
 */

$dbHost = getenv('FPBX_DB_HOST') ?: '127.0.0.1';
$dbName = getenv('FPBX_DB_NAME') ?: 'fusionpbx';
$dbUser = getenv('FPBX_DB_USER') ?: 'fusionpbx';
$dbPass = getenv('FPBX_DB_PASS') ?: 'fpbx_local_only';

function say($m) { echo "[defaults] $m\n"; }

try {
    $pdo = new PDO("pgsql:host={$dbHost};dbname={$dbName}", $dbUser, $dbPass, [
        PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
    ]);
} catch (Throwable $e) {
    say('数据库连不上，跳过：' . $e->getMessage());
    exit(0);
}

// ---------- 1. 默认设置：分机目录可见 ----------
$defaults = [
    ['directory_visible',       'boolean', 'true'],
    ['directory_exten_visible', 'boolean', 'true'],
    // 新建分机默认"一号一终端"：面板里的 Max Registrations，写 1。
    // 真正兜底的是 profile 里的 max-registrations-per-extension=1（见 fix-conf 3.5），
    // 这里只是让面板显示和实际行为一致，别让人以为还能开 3 台。
    ['max_registrations',       'text',    '1'],
];
foreach ($defaults as [$sub, $type, $val]) {
    $st = $pdo->prepare("SELECT 1 FROM v_default_settings
        WHERE default_setting_category = 'extension' AND default_setting_subcategory = :s LIMIT 1");
    $st->execute([':s' => $sub]);
    if (!$st->fetchColumn()) {
        $pdo->prepare("INSERT INTO v_default_settings
            (default_setting_uuid, default_setting_category, default_setting_subcategory,
             default_setting_name, default_setting_value, default_setting_enabled, insert_date)
            VALUES (gen_random_uuid(), 'extension', :s, :t, :v, true, now())")
            ->execute([':s' => $sub, ':t' => $type, ':v' => $val]);
        say("默认设置 extension/{$sub} = {$val}");
    }
}

// ---------- 1b. 存量分机：空的 Max Registrations 回填成 1 ----------
// 只补空值，不动面板里显式写过的 0（0 = 不限，留给"我要多终端"的人自己开）。
// 老库里这列是 text，空值是 NULL 或 ''，两种都算"没填"。
try {
    $n = $pdo->exec("UPDATE v_extensions SET max_registrations = '1'
                      WHERE max_registrations IS NULL OR btrim(max_registrations) = ''");
    if ($n > 0) {
        say("回填 max_registrations=1：{$n} 条");
    }
} catch (Throwable $e) {
    say('回填 max_registrations 失败：' . $e->getMessage());
}

// ---------- 拨号保护 ----------
$xmlInvalid = <<<'XML'
<extension name="fs-pbx-invalid-number" continue="false">
	<condition field="destination_number" expression="^(1\d{3})$">
		<condition field="${user_exists}" expression="false">
			<action application="answer"/>
			<action application="sleep" data="150"/>
			<action application="playback" data="/usr/share/freeswitch/sounds/zh/pbx-voice/vm-invalid-ext.wav"/>
			<action application="hangup" data="UNALLOCATED_NUMBER"/>
		</condition>
	</condition>
</extension>
XML;

$xmlNotReg = <<<'XML'
<extension name="fs-pbx-not-registered" continue="false">
	<condition field="destination_number" expression="^(1\d{3})$">
		<condition field="${user_exists}" expression="true">
			<condition field="${forward_user_not_registered_enabled}" expression="^true$" break="on-true"/>
			<condition field="${sofia_contact */${destination_number}@${domain_name}}" expression="error/user_not_registered">
				<action application="answer"/>
				<action application="sleep" data="150"/>
				<action application="playback" data="/usr/share/freeswitch/sounds/zh/pbx-voice/vm-unavailable.wav"/>
				<action application="hangup" data="USER_NOT_REGISTERED"/>
			</condition>
		</condition>
	</condition>
</extension>
XML;

// 顺序必须在 010_user_exists 之后、890_local_extension 之前：
// 否则 local_extension 会先 bridge 失败再交给 lua，兜底就轮不到了。
$rules = [
    ['fs-pbx-invalid-number', 15, $xmlInvalid],
    ['fs-pbx-not-registered', 16, $xmlNotReg],
];

$domains = $pdo->query("SELECT domain_uuid, domain_name FROM v_domains
                        WHERE domain_enabled = 'true'")->fetchAll(PDO::FETCH_ASSOC);

foreach ($domains as $d) {
    foreach ($rules as [$name, $order, $xml]) {
        $st = $pdo->prepare("SELECT dialplan_uuid FROM v_dialplans
            WHERE dialplan_name = :n AND dialplan_context = :c LIMIT 1");
        $st->execute([':n' => $name, ':c' => $d['domain_name']]);
        $uuid = $st->fetchColumn();
        if ($uuid) {
            // 内容随镜像升级同步；顺序号也纠正
            try {
                $pdo->prepare("UPDATE v_dialplans SET dialplan_xml = :x, dialplan_order = :o,
                               dialplan_enabled = true WHERE dialplan_uuid = :u")
                    ->execute([':x' => $xml, ':o' => $order, ':u' => $uuid]);
            } catch (Throwable $e) {
                say("域 {$d['domain_name']}：更新 {$name} 失败：" . $e->getMessage());
            }
        } else {
            // 注意：不要显式塞 app_uuid=NULL。老库（0.69 建起来的）里这列是
            // NOT NULL，显式 NULL 会覆盖默认值直接报错，整个脚本在这里中断，
            // 表现为「默认设置插进去了、拨号规则一条没有」。
            try {
                $pdo->prepare("INSERT INTO v_dialplans
                    (dialplan_uuid, domain_uuid, dialplan_name, dialplan_number, dialplan_order,
                     dialplan_enabled, dialplan_context, dialplan_continue, dialplan_xml, insert_date)
                    VALUES (gen_random_uuid(), :d, :n, '', :o, true, :c, 'false', :x, now())")
                    ->execute([':d' => $d['domain_uuid'], ':n' => $name, ':o' => $order,
                               ':c' => $d['domain_name'], ':x' => $xml]);
                say("域 {$d['domain_name']}：新增拨号规则 {$name}（order {$order}）");
            } catch (Throwable $e) {
                say("域 {$d['domain_name']}：新增 {$name} 失败：" . $e->getMessage());
            }
        }
    }
}

say('完成');
