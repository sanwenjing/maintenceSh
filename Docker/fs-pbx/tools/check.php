<?php
/**
 * check.php — 检查某个英文原文是否在词典里，并打印逐字符对比结果。
 * 用法：php check.php "英文原文" <app>
 */
$dict = [];
foreach (glob('/usr/local/share/fpbx-zh/*.php') as $f) {
    $a = include $f;
    if (is_array($a)) {
        $dict += $a;
    }
}
$needle = $argv[1];
echo "词典条数=" . count($dict) . "\n";
echo "直接命中=" . (isset($dict[$needle]) ? 'Y' : 'N') . "\n";

$app = isset($argv[2]) ? $argv[2] : 'call_center_active';
$text = [];
include '/var/www/fusionpbx/app/' . $app . '/app_languages.php';
foreach ($text as $k => $v) {
    $e = isset($v['en-us']) ? $v['en-us'] : '';
    if (stripos($e, substr($needle, 0, 10)) === 0 && !isset($dict[$e])) {
        echo "未命中 key=$k\n原文=[$e]\n原文hex=" . bin2hex($e) . "\n";
        echo "词典hex=" . bin2hex($needle) . "\n";
        break;
    }
}
