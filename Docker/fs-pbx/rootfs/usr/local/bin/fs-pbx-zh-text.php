<?php
/**
 * fs-pbx-zh-text.php — 把面板界面文案（app_languages.php）的 zh-cn 换成人工审校过的中文。
 *
 * 逻辑：以英文原文为键查词典（/usr/local/share/fpbx-zh/*.php），命中就覆盖该 key 的 zh-cn；
 *       未命中保留原值，并在 --miss 模式下汇报，便于逐批补齐。
 *
 * 用法：
 *   php fs-pbx-zh-text.php          # 就地覆盖
 *   php fs-pbx-zh-text.php --miss   # 只报告未收录词条（按出现次数排序）
 *   php fs-pbx-zh-text.php --dry    # 只统计可覆盖条数
 */
$opts = $argv;
$miss_only = in_array('--miss', $opts, true);
$dry = in_array('--dry', $opts, true);

$dict = [];
foreach (glob('/usr/local/share/fpbx-zh/*.php') as $f) {
    $d = include $f;
    if (is_array($d)) {
        $dict += $d;
    }
}
// 英文原文常带尾随空格（上游就这么写的），补一份去空格的键做兜底
foreach ($dict as $k => $v) {
    $t = trim($k);
    if ($t !== $k && !isset($dict[$t])) {
        $dict[$t] = $v;
    }
}

// 面板文案分散在四处：app/*（各功能页）、core/*（系统页）、
// resources/（全局按钮和通用词，Save/Advanced 就在这里）、themes/*（主题）。
// 早先只扫 app/*，所以 resources 里的按钮一直是上游机翻（Save→节省）。
$root = rtrim(getenv('FPBX_WEB_ROOT') ?: '/var/www/fusionpbx', '/');
$files = array_merge(
	glob($root . '/resources/app_languages.php') ?: [],
	glob($root . '/themes/*/app_languages.php') ?: [],
	glob($root . '/app/*/app_languages.php') ?: [],
	glob($root . '/core/*/app_languages.php') ?: []
);

function zh_esc($s)
{
    $s = str_replace("\r", '', $s);
    $s = str_replace('\\', '\\\\', $s);
    $s = str_replace('"', '\\"', $s);
    // 换行写成 \n 转义，保证每条文案仍是一行
    return str_replace("\n", '\\n', $s);
}

$total_changed = 0;
$miss = [];
$files_changed = 0;

foreach ($files as $f) {
    $lines = file($f, FILE_IGNORE_NEW_LINES);
    if ($lines === false) {
        continue;
    }

    // 先收集每个 key 的英文原文
    $en = [];
    foreach ($lines as $l) {
        if (preg_match('/^\$text\[\'([^\']+)\'\]\[\'en-us\'\]\s*=\s*"(.*)";\s*$/', $l, $m)) {
            $en[$m[1]] = stripcslashes($m[2]);
        }
    }

    if ($miss_only) {
        foreach ($lines as $l) {
            if (preg_match('/^\$text\[\'([^\']+)\'\]\[\'zh-cn\'\]/', $l, $m)) {
                $k = $m[1];
                $e = isset($en[$k]) ? $en[$k] : '';
                if ($e !== '' && !isset($dict[$e])) {
                    $miss[$e] = isset($miss[$e]) ? $miss[$e] + 1 : 1;
                }
            }
        }
        continue;
    }

    // 先记下哪些 key 本来就带 zh-cn 行，避免重复插入
    $has_zh = [];
    foreach ($lines as $l) {
        if (preg_match('/^\$text\[\'([^\']+)\'\]\[\'zh-cn\'\]/', $l, $m)) {
            $has_zh[$m[1]] = true;
        }
    }

    $out = [];
    $seen = [];
    $changed = 0;
    foreach ($lines as $l) {
        if (preg_match('/^(\$text\[\'([^\']+)\'\]\[\'zh-cn\'\]\s*=\s*)"(.*)";\s*$/', $l, $m)) {
            $k = $m[2];
            // 重复的 zh-cn 行直接丢弃，保证脚本可重复执行
            if (isset($seen[$k])) {
                continue;
            }
            $seen[$k] = true;
            $e = isset($en[$k]) ? $en[$k] : '';
            if ($e !== '' && isset($dict[$e])) {
                $out[] = $m[1] . '"' . zh_esc($dict[$e]) . '";';
                $changed++;
            } else {
                $out[] = $l;
                if ($e !== '') {
                    $miss[$e] = isset($miss[$e]) ? $miss[$e] + 1 : 1;
                }
            }
            continue;
        }

        $out[] = $l;

        // 没有 zh-cn 行、但词典有译文的，紧跟在 en-us 后面补一行
        if (preg_match('/^\$text\[\'([^\']+)\'\]\[\'en-us\'\]\s*=\s*"(.*)";\s*$/', $l, $m)) {
            $k = $m[1];
            $e = stripcslashes($m[2]);
            if (!isset($has_zh[$k]) && !isset($seen[$k]) && isset($dict[$e])) {
                $out[] = '$text[\'' . $k . '\'][\'zh-cn\'] = "' . zh_esc($dict[$e]) . '";';
                $seen[$k] = true;
                $has_zh[$k] = true;
                $changed++;
            }
        }
    }

    if ($changed > 0 && !$dry) {
        file_put_contents($f, implode("\n", $out) . "\n");
    }
    $total_changed += $changed;
    if ($changed > 0) {
        $files_changed++;
    }
}

if ($miss_only) {
    arsort($miss);
    fwrite(STDERR, "未收录词条：" . count($miss) . " 种\n");
    foreach ($miss as $e => $n) {
        echo $n . "\t" . $e . "\n";
    }
    exit(0);
}

$tag = $dry ? '[dry] ' : '';
fwrite(STDERR, $tag . "词典条数=" . count($dict) . " 覆盖词条=" . $total_changed . " 涉及文件=" . $files_changed . "\n");
