<?php
/**
 * 工具：密码生成与校验、fs_cli、配置同步。
 */
declare(strict_types=1);

/**
 * SIP 密码：20 位，四类必含，符号只从安全集取。
 *
 * 不用 0 O l I 1：话机屏幕上这几个字符分辨不清，用户照着抄会出错。
 * 不用 ; : @ & = + $ , ? / # [ ] " \ ' 和空格：这些是 SIP 保留字符，
 * 出现在 userinfo 或 URI 里会让解析出错，表现是"密码明明对了却注册不上"。
 */
function pwd_generate(int $len = 20): string
{
    $upper = 'ABCDEFGHJKLMNPQRSTUVWXYZ';
    $lower = 'abcdefghijkmnopqrstuvwxyz';
    $digit = '23456789';
    $symbol = '!%*-_.~';

    $out = [
        $upper[random_int(0, strlen($upper) - 1)],
        $lower[random_int(0, strlen($lower) - 1)],
        $digit[random_int(0, strlen($digit) - 1)],
        $symbol[random_int(0, strlen($symbol) - 1)],
    ];
    $all = $upper . $lower . $digit . $symbol;
    while (count($out) < $len) {
        $out[] = $all[random_int(0, strlen($all) - 1)];
    }
    for ($i = count($out) - 1; $i > 0; $i--) {
        $j = random_int(0, $i);
        $tmp     = $out[$i];
        $out[$i] = $out[$j];
        $out[$j] = $tmp;
    }
    return implode('', $out);
}

/**
 * 强度校验。返回空串表示合格，否则返回一句人话。
 * 长度门槛 16（策略生成 20，但手工指定的允许 16 起）。
 */
function pwd_check(string $pw): string
{
    if (strlen($pw) < 16) {
        return '密码至少 16 位';
    }
    if (strlen($pw) > 64) {
        return '密码不要超过 64 位';
    }
    if (!preg_match('/[A-Z]/', $pw)) {
        return '缺少大写字母';
    }
    if (!preg_match('/[a-z]/', $pw)) {
        return '缺少小写字母';
    }
    if (!preg_match('/[0-9]/', $pw)) {
        return '缺少数字';
    }
    if (!preg_match('/[!%*\-_.~]/', $pw)) {
        return '缺少符号，可用 ! % * - _ . ~';
    }
    if (strpbrk($pw, ";:@&=+$,?/#[]\"'\\ ") !== false) {
        return '含有 SIP 保留字符（; : @ & = + $ , ? / # [ ] " \\ \' 或空格）';
    }
    return '';
}

function fs_cli(string $cmd, int $timeout = 5): array
{
    $out = [];
    $rc  = 0;
    @exec('timeout ' . (int) $timeout . ' fs_cli -x ' . escapeshellarg($cmd) . ' 2>&1', $out, $rc);
    return ['ok' => $rc === 0, 'out' => implode("\n", $out), 'rc' => $rc];
}

function fs_up(): bool
{
    $r = fs_cli('status', 3);
    return $r['ok'] && stripos($r['out'], 'UP') !== false;
}

/**
 * 改库之后让配置生效：重建 XML + reloadxml。
 * 这是 API 唯一的"生效通道"，不让 API 自己拼 XML。
 */
function sync_conf(bool $reload = true): array
{
    $out = [];
    $rc  = 0;
    $cmd = 'php /usr/local/bin/fs-pbx-sync-conf.php' . ($reload ? ' --reload' : '');
    @exec($cmd . ' 2>&1', $out, $rc);
    return ['ok' => $rc === 0, 'out' => implode("\n", $out)];
}
