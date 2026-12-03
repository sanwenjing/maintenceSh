<?php
/**
 * fs-pbx-zh-audit.php — 导出面板全部界面文案，供人工审校中文。
 *
 * 用法：
 *   php fs-pbx-zh-audit.php            # 输出 TSV: app, key, en-us, zh-cn
 *   php fs-pbx-zh-audit.php --stat     # 只输出统计
 */
$root = getenv('FPBX_WEB_ROOT') ?: '/var/www/fusionpbx/app';
$stat_only = in_array('--stat', $argv, true);

$files = glob($root . '/*/app_languages.php');
$rows = [];
$missing = 0;

foreach ($files as $f) {
    $app = basename(dirname($f));
    $text = [];
    include $f;
    if (!is_array($text)) {
        continue;
    }
    foreach ($text as $key => $langs) {
        $en = isset($langs['en-us']) ? $langs['en-us'] : '';
        $zh = isset($langs['zh-cn']) ? $langs['zh-cn'] : '';
        if ($zh === '') {
            $missing++;
        }
        $rows[] = [$app, $key, $en, $zh];
    }
}

if ($stat_only) {
    $by_app = [];
    foreach ($rows as $r) {
        $by_app[$r[0]] = isset($by_app[$r[0]]) ? $by_app[$r[0]] + 1 : 1;
    }
    arsort($by_app);
    echo "files=" . count($files) . " entries=" . count($rows) . " missing_zh=" . $missing . "\n";
    foreach ($by_app as $a => $n) {
        echo str_pad($a, 24) . $n . "\n";
    }
    exit(0);
}

foreach ($rows as $r) {
    echo implode("\t", $r) . "\n";
}
