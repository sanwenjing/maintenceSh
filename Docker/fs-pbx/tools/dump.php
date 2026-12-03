<?php
/**
 * dump.php — 检查翻译覆盖情况。
 *   php dump.php               # 按模块列出未覆盖词条数量
 *   php dump.php <app> [...]   # 列出指定模块未覆盖的英文原文
 */
$dict = [];
foreach (glob('/usr/local/share/fpbx-zh/*.php') as $f) {
    $a = include $f;
    if (is_array($a)) {
        $dict += $a;
    }
}

$apps = array_slice($argv, 1);
if (empty($apps)) {
    $miss = [];
    $total_all = 0;
    $hit_all = 0;
    foreach (glob('/var/www/fusionpbx/app/*/app_languages.php') as $f) {
        $app = basename(dirname($f));
        $text = [];
        include $f;
        $n = 0;
        foreach ($text as $v) {
            $e = isset($v['en-us']) ? $v['en-us'] : '';
            if ($e === '') {
                continue;
            }
            $total_all++;
            if (isset($dict[$e])) {
                $hit_all++;
            } else {
                $n++;
            }
        }
        if ($n > 0) {
            $miss[$app] = $n;
        }
    }
    printf("词典=%d  总词条=%d  已覆盖=%d  未覆盖=%d  覆盖率=%.1f%%\n",
        count($dict), $total_all, $hit_all, $total_all - $hit_all,
        $total_all ? $hit_all * 100.0 / $total_all : 0);
    arsort($miss);
    foreach ($miss as $app => $n) {
        echo str_pad($app, 24) . $n . "\n";
    }
    exit(0);
}

foreach ($apps as $app) {
    $file = '/var/www/fusionpbx/app/' . $app . '/app_languages.php';
    if (!is_file($file)) {
        echo "### " . $app . " (missing)\n";
        continue;
    }
    $text = [];
    include $file;
    echo "### " . $app . "\n";
    foreach ($text as $v) {
        $e = isset($v['en-us']) ? $v['en-us'] : '';
        if ($e !== '' && !isset($dict[$e])) {
            echo $e . "\n";
        }
    }
}
