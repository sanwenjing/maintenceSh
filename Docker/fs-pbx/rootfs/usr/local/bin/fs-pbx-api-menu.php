<?php
/*
 * 幂等注册「API 令牌」菜单项与权限。
 * 由 bootstrap 每次启动调用，也可以手动跑：php /usr/local/bin/fs-pbx-api-menu.php
 *
 * 为什么不用 FusionPBX 的 app_config.php 注册：
 * 上游的 --apps 升级只在首建库时跑，之后加文件不会重扫，菜单永远出不来。
 * 这里直接写 v_menu_items / v_menu_item_groups / v_group_permissions，跑多少次都一样。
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
    fwrite(STDERR, "[api-menu] 连不上数据库：" . $e->getMessage() . "\n");
    exit(1);
}

// 1) 定位 default 菜单与 Advanced 分组
$menu_uuid = $pdo->query("select menu_uuid from v_menus where menu_name = 'default' limit 1")->fetchColumn();
if (!$menu_uuid) {
    echo "[api-menu] 找不到 default 菜单，跳过\n";
    exit(0);
}

$st = $pdo->query("select menu_item_uuid from v_menu_items
                   where menu_item_title = 'Advanced' and coalesce(menu_item_parent_uuid::text, '') = ''
                   limit 1");
$adv_uuid = $st->fetchColumn() ?: null;

// 2) 菜单项：按 link 判断是否已存在
$link = '/app/api_tokens/api_tokens.php';
$st = $pdo->prepare("select menu_item_uuid from v_menu_items where menu_item_link = ? limit 1");
$st->execute([$link]);
$item_uuid = $st->fetchColumn();

if (!$item_uuid) {
    $ins = $pdo->prepare("insert into v_menu_items
        (menu_item_uuid, uuid, menu_uuid, menu_item_parent_uuid, menu_item_title, menu_item_link,
         menu_item_icon, menu_item_category, menu_item_order, insert_date)
        values (gen_random_uuid(), gen_random_uuid(), ?, ?, ?, ?, ?, ?, ?, now())");
    $ins->execute([$menu_uuid, $adv_uuid, 'API 令牌', $link, 'key', 'internal', 35]);
    $item_uuid = $pdo->query("select menu_item_uuid from v_menu_items where menu_item_link = " .
        $pdo->quote($link) . " limit 1")->fetchColumn();
    echo "[api-menu] 已注册菜单项 API 令牌\n";
}

// FusionPBX 渲染菜单用 uuid 当 key，空值会被跳过，补齐
$pdo->exec("update v_menu_items set uuid = gen_random_uuid()
            where menu_item_link = " . $pdo->quote($link) . " and uuid is null");

// 3) 菜单标题多语言
// 渲染菜单的 SQL 是 v_menu_items inner join v_menu_languages，
// 只插 v_menu_items 不插语言行，菜单项会被 join 掉、面板上永远看不到。
foreach (['zh-cn' => 'API 令牌', 'en-us' => 'API Tokens'] as $lang => $title) {
    $st = $pdo->prepare("select 1 from v_menu_languages where menu_item_uuid = ? and menu_language = ? limit 1");
    $st->execute([$item_uuid, $lang]);
    if (!$st->fetchColumn()) {
        $pdo->prepare("insert into v_menu_languages
            (menu_language_uuid, menu_uuid, menu_item_uuid, menu_language, menu_item_title, insert_date)
            values (gen_random_uuid(), ?, ?, ?, ?, now())")
            ->execute([$menu_uuid, $item_uuid, $lang, $title]);
        echo "[api-menu] 标题语言 $lang\n";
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
        echo "[api-menu] 菜单授权 $gname\n";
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
                         where permission_name = 'api_token_manage' and group_name = ? limit 1");
    $st->execute([$gname]);
    if (!$st->fetchColumn()) {
        $pdo->prepare("insert into v_group_permissions
            (group_permission_uuid, permission_name, permission_protected, permission_assigned,
             group_name, group_uuid, insert_date)
            values (gen_random_uuid(), 'api_token_manage', 'true', 'true', ?, ?, now())")
            ->execute([$gname, $guuid]);
        echo "[api-menu] 权限 api_token_manage -> $gname\n";
    }
}

// 6) 菜单有缓存，改完清掉，下一次请求就按新菜单渲染
foreach (glob('/var/cache/fusionpbx/*') ?: [] as $f) {
    if (is_file($f)) {
        @unlink($f);
    }
}

echo "[api-menu] 完成\n";
