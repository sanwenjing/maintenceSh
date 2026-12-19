<?php
/*
 * 幂等注册「短信记录」菜单项与权限。
 * 由 bootstrap 每次启动调用，也可以手动跑：php /usr/local/bin/fs-pbx-sms-menu.php
 *
 * 与 fs-pbx-api-menu.php 同一套做法：不走 FusionPBX 的 app_config.php（上游 --apps
 * 升级只在首建库时跑一次，之后加的 app 不会进菜单），直接写
 * v_menu_items / v_menu_languages / v_menu_item_groups / v_group_permissions。
 * 菜单挂在 Applications（应用）分组下，挨着「通话记录」。
 * 跑多少次结果都一样。
 */
declare(strict_types=1);

$conf_file = '/etc/fusionpbx/config.conf';

function conf_get(string $file, string $key): ?string
{
    if (!is_file($file)) {
        return null;
    }
    foreach (file($file, FILE_IGNORE_NEW_LINES) as $line) {
        $line = trim($line);
        if ($line === '' || $line[0] === '#' || $line[0] === ';') {
            continue;
        }
        $p = strpos($line, '=');
        if ($p === false) {
            continue;
        }
        if (trim(substr($line, 0, $p)) === $key) {
            return trim(substr($line, $p + 1));
        }
    }
    return null;
}

$host = conf_get($conf_file, 'database.0.host') ?: '127.0.0.1';
$name = conf_get($conf_file, 'database.0.name') ?: 'fusionpbx';
$user = conf_get($conf_file, 'database.0.username') ?: 'fusionpbx';
$pass = conf_get($conf_file, 'database.0.password') ?: '';

try {
    $pdo = new PDO(
        "pgsql:host=$host;port=5432;dbname=$name",
        $user,
        $pass,
        [PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION]
    );
} catch (Throwable $e) {
    fwrite(STDERR, "[sms-menu] 连不上数据库：" . $e->getMessage() . "\n");
    exit(1);
}

// 1) 定位 default 菜单与 Applications 分组（v_menu_items 里标题始终是英文，
//    中文只写在 v_menu_languages，所以按英文标题找父级）
$menu_uuid = $pdo->query("select menu_uuid from v_menus where menu_name = 'default' limit 1")->fetchColumn();
if (!$menu_uuid) {
    echo "[sms-menu] 找不到 default 菜单，跳过\n";
    exit(0);
}

$st = $pdo->query("select menu_item_uuid from v_menu_items
                   where menu_item_title = 'Applications' and coalesce(menu_item_parent_uuid::text, '') = ''
                   limit 1");
$parent_uuid = $st->fetchColumn() ?: null;

// 2) 菜单项：按 link 判断是否已存在
$link = '/app/pbx_sms/sms.php';
$st = $pdo->prepare("select menu_item_uuid from v_menu_items where menu_item_link = ? limit 1");
$st->execute([$link]);
$item_uuid = $st->fetchColumn();

if (!$item_uuid) {
    $ins = $pdo->prepare("insert into v_menu_items
        (menu_item_uuid, uuid, menu_uuid, menu_item_parent_uuid, menu_item_title, menu_item_link,
         menu_item_icon, menu_item_category, menu_item_order, insert_date)
        values (gen_random_uuid(), gen_random_uuid(), ?, ?, ?, ?, ?, ?, ?, now())");
    $ins->execute([$menu_uuid, $parent_uuid, 'SMS Records', $link, '', 'internal', null]);
    $item_uuid = $pdo->query("select menu_item_uuid from v_menu_items where menu_item_link = " .
        $pdo->quote($link) . " limit 1")->fetchColumn();
    echo "[sms-menu] 已注册菜单项 短信记录\n";
}

// FusionPBX 渲染菜单用 uuid 当 key，空值会被跳过，补齐
$pdo->exec("update v_menu_items set uuid = gen_random_uuid()
            where menu_item_link = " . $pdo->quote($link) . " and uuid is null");

// 3) 菜单标题多语言
// 渲染菜单的 SQL 是 v_menu_items inner join v_menu_languages，
// 只插 v_menu_items 不插语言行，菜单项会被 join 掉、面板上永远看不到。
foreach (['zh-cn' => '短信记录', 'en-us' => 'SMS Records'] as $lang => $title) {
    $st = $pdo->prepare("select 1 from v_menu_languages where menu_item_uuid = ? and menu_language = ? limit 1");
    $st->execute([$item_uuid, $lang]);
    if (!$st->fetchColumn()) {
        $pdo->prepare("insert into v_menu_languages
            (menu_language_uuid, menu_uuid, menu_item_uuid, menu_language, menu_item_title, insert_date)
            values (gen_random_uuid(), ?, ?, ?, ?, now())")
            ->execute([$menu_uuid, $item_uuid, $lang, $title]);
        echo "[sms-menu] 标题语言 $lang\n";
    }
}

// 4) 组可见性
foreach (['superadmin', 'admin'] as $gname) {
    $st = $pdo->prepare("select group_uuid from v_groups where group_name = ? limit 1");
    $st->execute([$gname]);
    $guuid = $st->fetchColumn();
    if (!$guuid) {
        continue;
    }
    $st = $pdo->prepare("select 1 from v_menu_item_groups where menu_item_uuid = ? and group_name = ? limit 1");
    $st->execute([$item_uuid, $gname]);
    if (!$st->fetchColumn()) {
        $pdo->prepare("insert into v_menu_item_groups
            (menu_item_group_uuid, menu_uuid, menu_item_uuid, group_name, group_uuid, insert_date)
            values (gen_random_uuid(), ?, ?, ?, ?, now())")
            ->execute([$menu_uuid, $item_uuid, $gname, $guuid]);
        echo "[sms-menu] 菜单授权 $gname\n";
    }
}

// 5) 页面权限
foreach (['superadmin', 'admin'] as $gname) {
    $st = $pdo->prepare("select group_uuid from v_groups where group_name = ? limit 1");
    $st->execute([$gname]);
    $guuid = $st->fetchColumn();
    if (!$guuid) {
        continue;
    }
    $st = $pdo->prepare("select 1 from v_group_permissions
                         where permission_name = 'pbx_sms_view' and group_name = ? limit 1");
    $st->execute([$gname]);
    if (!$st->fetchColumn()) {
        $pdo->prepare("insert into v_group_permissions
            (group_permission_uuid, permission_name, permission_protected, permission_assigned,
             group_name, group_uuid, insert_date)
            values (gen_random_uuid(), 'pbx_sms_view', 'true', 'true', ?, ?, now())")
            ->execute([$gname, $guuid]);
        echo "[sms-menu] 权限 pbx_sms_view -> $gname\n";
    }
}

// 6) 菜单有缓存，改完清掉，下一次请求就按新菜单渲染
foreach (glob('/var/cache/fusionpbx/*') ?: [] as $f) {
    if (is_file($f)) {
        @unlink($f);
    }
}

echo "[sms-menu] 完成\n";