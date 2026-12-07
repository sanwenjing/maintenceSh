#!/usr/bin/env php
<?php
/**
 * fs-pbx-sync-conf —— 把数据库里的分机、拨号方案导出成 FreeSWITCH 能直接读的 XML。
 *
 * 为什么需要它：FusionPBX 平时是靠面板保存时顺手写文件的，写在哪、写不写全
 * 取决于当时的会话上下文。容器重建、或从别处导入了数据，配置文件就丢了，
 * 表现是「分机注册得上、一拨号就 NO_ROUTE_DESTINATION」。
 * 这个脚本让配置文件成为数据库的派生物：每次启动重建一遍，天生自愈。
 *
 * 幂等：可反复执行。用法：
 *   php fs-pbx-sync-conf.php            仅生成文件
 *   php fs-pbx-sync-conf.php --reload   生成后让运行中的 FS 重载
 */

$conf = '/etc/freeswitch';
$reload = in_array('--reload', $argv, true);

$dbHost = getenv('FPBX_DB_HOST') ?: '127.0.0.1';
$dbName = getenv('FPBX_DB_NAME') ?: 'fusionpbx';
$dbUser = getenv('FPBX_DB_USER') ?: 'fusionpbx';
$dbPass = getenv('FPBX_DB_PASS') ?: 'fpbx_local_only';

function say($m) { echo "[sync-conf] $m\n"; }

try {
    $pdo = new PDO("pgsql:host={$dbHost};dbname={$dbName}", $dbUser, $dbPass, [
        PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
    ]);
} catch (Throwable $e) {
    say('数据库连不上，跳过：' . $e->getMessage());
    exit(0); // 不让启动流程因为这个失败
}

function xmlv($s) { return htmlspecialchars((string)$s, ENT_QUOTES | ENT_XML1, 'UTF-8'); }

/** 数据库布尔值：pdo_pgsql 可能给 bool、't'、'true'、'1' */
function is_true($v) { return in_array($v, [true, 1, '1', 't', 'true', 'TRUE'], true); }

/** 生成并写入文件；内容没变就不动 mtime，返回是否真的改了 */
$GLOBALS['changed'] = 0;
function put_file($path, $content) {
    if (is_file($path)) {
        $old = file_get_contents($path);
        if ($old === $content) { return false; }
    }
    $dir = dirname($path);
    if (!is_dir($dir)) { mkdir($dir, 0750, true); }
    file_put_contents($path, $content);
    $GLOBALS['changed']++;
    return true;
}

/** 生成一个分机的 <user> 节点 */
function user_xml(array $e, string $domain) {
    $num  = $e['extension'];
    $pass = (string)$e['password'];
    $dial = '{^^:sip_invite_domain=${domain_name}:presence_id=${dialed_user}@${dialed_domain}}'
          . '${sofia_contact(${dialed_user}@${dialed_domain})}';

    $p = [];
    $p[] = '      <param name="password" value="' . xmlv($pass) . '"/>';
    if (!empty($e['voicemail_id'])) {
        $p[] = '      <param name="vm-password" value="' . xmlv($e['voicemail_password'] ?? $num) . '"/>';
        $p[] = '      <param name="vm-enabled" value="' . (is_true($e['voicemail_enabled']) ? 'true' : 'false') . '"/>';
        $p[] = '      <param name="vm-attach-file" value="' . (($e['voicemail_file'] ?? '') === 'attach' ? 'true' : 'false') . '"/>';
        $p[] = '      <param name="vm-keep-local-after-email" value="' . (is_true($e['voicemail_local_after_email'] ?? true) ? 'true' : 'false') . '"/>';
        if (!empty($e['voicemail_mail_to'])) {
            $p[] = '      <param name="vm-email-all-messages" value="true"/>';
            $p[] = '      <param name="vm-mailto" value="' . xmlv($e['voicemail_mail_to']) . '"/>';
        }
    } else {
        $p[] = '      <param name="vm-enabled" value="false"/>';
    }
    if (!empty($e['mwi_account'])) {
        $p[] = '      <param name="MWI-Account" value="' . xmlv($e['mwi_account']) . '"/>';
    }
    if (!empty($e['auth_acl'])) {
        $p[] = '      <param name="auth-acl" value="' . xmlv($e['auth_acl']) . '"/>';
    }
    $p[] = '      <param name="dial-string" value="' . xmlv($dial) . '"/>';

    $v = [];
    $v[] = '      <variable name="domain_name" value="' . xmlv($domain) . '"/>';
    $v[] = '      <variable name="domain_uuid" value="' . xmlv($e['domain_uuid']) . '"/>';
    $v[] = '      <variable name="extension_uuid" value="' . xmlv($e['extension_uuid']) . '"/>';
    $v[] = '      <variable name="accountcode" value="' . xmlv($e['accountcode'] ?: $domain) . '"/>';
    $v[] = '      <variable name="user_context" value="' . xmlv($e['user_context'] ?: $domain) . '"/>';
    foreach ([
        'effective_caller_id_name', 'effective_caller_id_number',
        'outbound_caller_id_name', 'outbound_caller_id_number',
        'emergency_caller_id_name', 'emergency_caller_id_number',
        'call_group', 'user_record', 'hold_music', 'toll_allow', 'call_timeout',
        'limit_destination', 'sip_force_contact', 'sip_force_expires',
        'absolute_codec_string', 'nibble_account',
    ] as $k) {
        if (!empty($e[$k])) {
            $v[] = '      <variable name="' . $k . '" value="' . xmlv($e[$k]) . '"/>';
        }
    }
    $v[] = '      <variable name="limit_max" value="' . xmlv(!empty($e['limit_max']) ? $e['limit_max'] : '5') . '"/>';
    if (!empty($e['directory_visible'])) {
        $v[] = '      <variable name="directory-visible" value="' . xmlv($e['directory_visible']) . '"/>';
    }
    if (!empty($e['directory_exten_visible'])) {
        $v[] = '      <variable name="directory_exten_visible" value="' . xmlv($e['directory_exten_visible']) . '"/>';
    }
    switch ($e['sip_bypass_media'] ?? '') {
        case 'bypass-media':             $v[] = '      <variable name="bypass_media" value="true"/>'; break;
        case 'bypass-media-after-bridge':$v[] = '      <variable name="bypass_media_after_bridge" value="true"/>'; break;
        case 'proxy-media':              $v[] = '      <variable name="proxy_media" value="true"/>'; break;
    }

    return "  <user id=\"" . xmlv($num) . "\">\n"
         . "    <params>\n" . implode("\n", $p) . "\n    </params>\n"
         . "    <variables>\n" . implode("\n", $v) . "\n    </variables>\n"
         . "  </user>\n";
}

$domains = $pdo->query("SELECT domain_uuid, domain_name FROM v_domains WHERE domain_enabled = 'true'")->fetchAll(PDO::FETCH_ASSOC);
if (!$domains) { say('没有启用的域，什么也不做'); exit(0); }

$sqlExt = "SELECT e.*, v.voicemail_id, v.voicemail_password, v.voicemail_enabled,
                  v.voicemail_file, v.voicemail_local_after_email, v.voicemail_mail_to
           FROM v_extensions e
           LEFT JOIN v_voicemails v
                  ON cast(v.voicemail_id as varchar) = coalesce(nullif(e.number_alias,''), e.extension)
                 AND v.domain_uuid = e.domain_uuid
           WHERE e.domain_uuid = :d AND e.enabled = 'true'
           ORDER BY e.extension";

$sqlDp = "SELECT dialplan_uuid, dialplan_name, coalesce(dialplan_order,0) AS ord, dialplan_xml
          FROM v_dialplans
          WHERE (dialplan_context = :d OR dialplan_context = 'global' OR dialplan_context = '\${domain_name}')
            AND dialplan_enabled = true AND dialplan_xml IS NOT NULL
          ORDER BY dialplan_order, dialplan_name";

foreach ($domains as $d) {
    $uuid = $d['domain_uuid'];
    $name = $d['domain_name'];
    $safe = preg_replace('/[^A-Za-z0-9._-]/', '_', $name);

    // ---- 分机目录 ----
    // 先算好应该有哪些文件、内容是什么，再和磁盘比：
    // 分机被删掉的文件清理掉，内容没变的不动（以前是先全删再全写，
    // 结果每分钟的巡检都在重写文件、白白触发重载）。
    $dir = "$conf/directory/$safe";
    if (!is_dir($dir)) { mkdir($dir, 0750, true); }

    $st = $pdo->prepare($sqlExt);
    $st->execute([':d' => $uuid]);
    $exts = $st->fetchAll(PDO::FETCH_ASSOC);

    $users = '';
    $groups = [];
    $expectExt = [];
    foreach ($exts as $e) {
        $num = !empty($e['number_alias']) ? $e['number_alias'] : $e['extension'];
        $expectExt["v_{$num}.xml"] = "<include>\n" . user_xml($e, $name) . "</include>\n";
        $users .= '          <user id="' . xmlv($num) . '" type="pointer"/>' . "\n";
        foreach (array_filter(array_map('trim', explode(';', str_replace(',', ';', (string)$e['call_group'])))) as $g) {
            $groups[$g][] = $num;
        }
    }

    foreach (glob("$dir/v_*.xml") ?: [] as $old) {
        if (!isset($expectExt[basename($old)])) { @unlink($old); $GLOBALS['changed']++; }
    }
    foreach ($expectExt as $fn => $content) {
        put_file("$dir/$fn", $content);
    }

    $groupXml = '';
    foreach ($groups as $g => $members) {
        $groupXml .= '      <group name="' . xmlv($g) . "\">\n        <users>\n";
        foreach (array_unique($members) as $m) {
            $groupXml .= '          <user id="' . xmlv($m) . "\" type=\"pointer\"/>\n";
        }
        $groupXml .= "        </users>\n      </group>\n";
    }

    $domainXml = "<include>\n  <domain name=\"" . xmlv($name) . "\">\n"
        . "    <params>\n    </params>\n"
        . "    <variables>\n"
        . "      <variable name=\"record_stereo\" value=\"true\"/>\n"
        . "      <variable name=\"default_gateway\" value=\"\$\${default_provider}\"/>\n"
        . "      <variable name=\"transfer_fallback_extension\" value=\"operator\"/>\n"
        . "    </variables>\n"
        . "    <groups>\n"
        . "      <group name=\"" . xmlv($name) . "\">\n        <users>\n"
        . "          <X-PRE-PROCESS cmd=\"include\" data=\"" . xmlv($safe) . "/*.xml\"/>\n"
        . "        </users>\n      </group>\n"
        . $groupXml
        . "    </groups>\n  </domain>\n</include>\n";
    put_file("$conf/directory/$safe.xml", $domainXml);

    // ---- 拨号方案 ----
    // 先算出应该长什么样，和磁盘上现有内容逐字节比；完全一致就一个文件都不碰，
    // 这样每分钟跑一次的巡检不会反复重写文件、也不会触发无意义的重载。
    $dpDir = "$conf/dialplan/$safe";
    $st = $pdo->prepare($sqlDp);
    $st->execute([':d' => $name]);
    $dps = $st->fetchAll(PDO::FETCH_ASSOC);

    $expect = [];
    foreach ($dps as $dp) {
        $fname = sprintf('%03d_%s.xml', (int)$dp['ord'],
            preg_replace('/[^A-Za-z0-9_-]/', '_', str_replace(' ', '_', $dp['dialplan_name'])));
        $expect[$fname] = "<include>\n" . $dp['dialplan_xml'] . "\n</include>\n";
    }

    $current = [];
    foreach (glob("$dpDir/*.xml") ?: [] as $old) {
        $current[basename($old)] = file_get_contents($old);
    }

    if ($current !== $expect) {
        if (!is_dir($dpDir)) { mkdir($dpDir, 0750, true); }
        foreach (array_keys($current) as $oldName) {
            if (!isset($expect[$oldName])) { @unlink("$dpDir/$oldName"); $GLOBALS['changed']++; }
        }
        foreach ($expect as $fname => $content) {
            put_file("$dpDir/$fname", $content);
        }
    }

    put_file("$conf/dialplan/$safe.xml",
        "<include>\n  <context name=\"" . xmlv($name) . "\">\n"
        . "    <X-PRE-PROCESS cmd=\"include\" data=\"" . xmlv($safe) . "/*.xml\"/>\n"
        . "  </context>\n</include>\n");

    say("域 {$name}：分机 " . count($exts) . " 个，拨号方案 " . count($dps) . " 条");
}

// ---- 外线网关 ----
// external profile 的 XML 里本来就有 <X-PRE-PROCESS cmd="include" data="external/*.xml"/>，
// 所以只要往 sip_profiles/<profile>/ 写文件，reloadxml + rescan 就能把它注册上去。
// 不需要碰 profile 本身，也不需要重启服务。
$gwByProfile = [];
try {
    $gws = $pdo->query("SELECT * FROM v_gateways WHERE enabled = 'true' ORDER BY gateway")->fetchAll(PDO::FETCH_ASSOC);
} catch (Throwable $e) {
    $gws = [];
}
foreach ($gws as $g) {
    $name = trim((string)($g['gateway'] ?? ''));
    if ($name === '') { continue; }
    $prof = preg_replace('/[^A-Za-z0-9_-]/', '', (string)($g['profile'] ?? '')) ?: 'external';
    $gwByProfile[$prof][$name] = $g;
}

// 要清理的 profile 目录 = 数据里有的 ∪ 磁盘上已经存在的（否则删掉最后一个网关就没人清）
$profDirs = [];
foreach (glob("$conf/sip_profiles/*", GLOB_ONLYDIR) ?: [] as $d) { $profDirs[basename($d)] = true; }
foreach (array_keys($gwByProfile) as $p) { $profDirs[$p] = true; }

$expectGwFiles = [];
foreach (array_keys($profDirs) as $prof) {
    $list = $gwByProfile[$prof] ?? [];
    $dir = "$conf/sip_profiles/$prof";
    if (!is_dir($dir)) { mkdir($dir, 0770, true); }
    $expect = [];
    foreach ($list as $name => $g) {
        $p = ['  <param name="register" value="' . (is_true($g['register'] ?? 'true') ? 'true' : 'false') . '"/>'];
        foreach ([
            'username'        => 'username',
            'password'        => 'password',
            'realm'           => 'realm',
            'from-user'       => 'from_user',
            'from-domain'     => 'from_domain',
            'proxy'           => 'proxy',
            'outbound-proxy'  => 'outbound_proxy',
            'extension'       => 'extension',
            'context'         => 'context',
            'register-transport' => 'register_transport',
            'contact-params'  => 'contact_params',
        ] as $k => $col) {
            $v = $g[$col] ?? '';
            if ($v !== '' && $v !== null) {
                $p[] = '  <param name="' . $k . '" value="' . xmlv($v) . '"/>';
            }
        }
        if (!empty($g['register_expires'])) {
            $p[] = '  <param name="expire-seconds" value="' . xmlv($g['register_expires']) . '"/>';
        }
        if (!empty($g['caller_id_in_from'])) {
            $p[] = '  <param name="caller-id-in-from" value="' . (is_true($g['caller_id_in_from']) ? 'true' : 'false') . '"/>';
        }
        if (!empty($g['distinct_to'])) {
            $p[] = '  <param name="distinct-to" value="' . (is_true($g['distinct_to']) ? 'true' : 'false') . '"/>';
        }
        $expect["{$name}.xml"] = '<gateway name="' . xmlv($name) . "\">\n" . implode("\n", $p) . "\n</gateway>\n";
    }
    foreach (glob("$dir/*.xml") ?: [] as $old) {
        // 只清我们自己生成的，别碰 profile 自带的文件
        if ($old === "$conf/sip_profiles/{$prof}.xml") { continue; }
        if (!isset($expect[basename($old)])) { @unlink($old); $GLOBALS['changed']++; }
    }
    foreach ($expect as $fn => $content) {
        put_file("$dir/$fn", $content);
    }
    $expectGwFiles[$prof] = count($expect);
}
say('网关：' . ($expectGwFiles ? json_encode($expectGwFiles, JSON_UNESCAPED_UNICODE) : '0 条'));

// 权限：面板(nginx)要能写，FS(freeswitch)要能读
@system("chown -R nginx:freeswitch '$conf/directory' '$conf/dialplan' '$conf/sip_profiles' 2>/dev/null");
@system("chmod -R u+rwX,g+rX,o-rwx '$conf/directory' '$conf/dialplan' '$conf/sip_profiles' 2>/dev/null");

if ($reload && $GLOBALS['changed'] > 0) {
    @system('fs_cli -x reloadxml >/dev/null 2>&1');
    say('配置有变动（' . $GLOBALS['changed'] . ' 处），已通知 FreeSWITCH 重载');
} elseif ($reload) {
    say('配置无变动，跳过重载');
}

say('完成');
