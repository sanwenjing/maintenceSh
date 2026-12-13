<?php
/**
 * 自描述：openapi.json（机器读）与 help（人读）。
 *
 * 两者都从 routes.php 渲染 —— 唯一真相源是路由表，不是任何一份手写文档。
 */
declare(strict_types=1);

function doc_type_to_openapi(string $t): string
{
    switch ($t) {
        case 'bool':
            return 'boolean';
        case 'int':
            return 'integer';
        case 'date':
            return 'string';
        default:
            return 'string';
    }
}

/**
 * 注册策略的"实际生效值"，直接从 profile XML 读，不从常量抄 ——
 * 免得文档和现场不一致（fix-conf 每次启动钉一遍，面板保存会重生该文件）。
 */
function doc_sip_policy(): array
{
    $px = '/etc/freeswitch/sip_profiles/internal.xml';
    $xml = is_readable($px) ? (string) file_get_contents($px) : '';
    $pick = function (string $name, ?int $dflt) use ($xml): ?int {
        if ($xml !== ''
            && preg_match('#name="' . preg_quote($name, '#') . '"\s+value="(\d+)"#', $xml, $m)) {
            return (int) $m[1];
        }
        return $dflt;
    };

    return [
        'max_registrations_per_extension' => $pick('max-registrations-per-extension', 1),
        'sip_force_expires'               => $pick('sip-force-expires', 300),
        'note' => '一个分机号只允许一台终端在线：同一账号第二台注册会被 403 拒绝（FreeSWITCH '
            . '日志 "reaching max allowed registrations"）。注册租约强制 300 秒，所以被拒的最长时间'
            . '不超过 5 分钟（旧绑定到期即可）。上限来自 profile，覆盖所有分机；分机上的 '
            . 'Max Registrations 字段只是显示，填别的值不生效（实测）。',
    ];
}

function doc_capabilities(): array
{
    return [
        'api_version'   => pbx_version('api_version'),
        'path_version'  => 'v1',
        'image_version' => pbx_version('image_version'),
        'sip_policy'  => doc_sip_policy(),
        'features'    => [
            'recording'       => true,
            'extensions'      => true,
            'voicemail'       => true,
            'cdr'             => true,
            'security_events' => is_readable(sec_log_path()),
            'fail2ban'        => false,
            'blocklist'       => true,
            'gateways'        => false,
            'dialplans'       => false,
            'queues'          => false,
        ],
        'password_policy' => [
            'length'  => 20,
            'symbols' => '!%*-_.~',
            'min_len' => 16,
        ],
    ];
}

function doc_openapi(array $args): void
{
    $routes = require PBXAPI_ROOT . '/routes.php';

    $paths = [];
    foreach ($routes as $r) {
        $p = $r['path'];
        $m = strtolower($r['method']);
        $meta = $r['meta'] ?? [];

        $op = [
            'summary'     => $meta['summary'] ?? '',
            'description' => $meta['desc'] ?? '',
            'responses'   => [
                '200' => ['description' => '成功'],
                '400' => ['description' => '参数错误'],
                '401' => ['description' => '未认证'],
                '403' => ['description' => '权限不足'],
                '404' => ['description' => '资源不存在'],
            ],
        ];

        $params    = [];
        $bodyProps = [];
        $bodyReq   = [];

        foreach (($meta['params'] ?? []) as $pp) {
            $in = $pp['in'] ?? 'query';
            if ($in === 'body') {
                $bodyProps[$pp['name']] = [
                    'type'        => doc_type_to_openapi($pp['type'] ?? 'string'),
                    'description' => $pp['desc'] ?? '',
                ];
                if (!empty($pp['required'])) {
                    $bodyReq[] = $pp['name'];
                }
            } else {
                $params[] = [
                    'name'        => $pp['name'],
                    'in'          => $in,
                    'required'    => !empty($pp['required']),
                    'description' => $pp['desc'] ?? '',
                    'schema'      => ['type' => doc_type_to_openapi($pp['type'] ?? 'string')],
                ];
            }
        }

        if ($params) {
            $op['parameters'] = $params;
        }
        if ($bodyProps) {
            $op['requestBody'] = [
                'content' => ['application/json' => ['schema' => [
                    'type'       => 'object',
                    'properties' => $bodyProps,
                    'required'   => $bodyReq,
                ]]],
            ];
        }
        if (($r['scope'] ?? 'public') !== 'public') {
            $op['security'] = [['bearerAuth' => []]];
            $op['x-pbx-scope'] = $r['scope'];
        }

        $paths[$p][$m] = $op;
    }

    $doc = [
        'openapi'    => '3.0.3',
        'info'       => [
            'title'       => 'PBX 管理接口',
            'description' => 'FreeSWITCH 管理接口。PBX 只执行，判断与界面在 Host 侧。',
            'version'     => pbx_version('api_version'),
        ],
        'servers'    => [['url' => '/']],
        'components' => [
            'securitySchemes' => [
                'bearerAuth' => ['type' => 'http', 'scheme' => 'bearer'],
            ],
        ],
        'x-capabilities' => doc_capabilities(),
        'paths'          => $paths,
    ];

    json_out($doc);
}

function doc_help(array $args): void
{
    $routes = require PBXAPI_ROOT . '/routes.php';

    // 带有效 token 才显示参数细节；否则只列接口名与版本
    $detailed = false;
    $hdr = $_SERVER['HTTP_AUTHORIZATION'] ?? '';
    if (preg_match('/^Bearer\s+(\S+)/i', $hdr, $m)) {
        $t = token_find($m[1]);
        $detailed = ($t !== null && token_alive($t));
    }

    $e = function ($s): string {
        return htmlspecialchars((string) $s, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
    };

    $cap = doc_capabilities();
    $rows = '';
    foreach ($routes as $r) {
        $meta = $r['meta'] ?? [];
        $rows .= '<tr>';
        $rows .= '<td><code>' . $e($r['method']) . '</code></td>';
        $rows .= '<td><code>' . $e($r['path']) . '</code></td>';
        $rows .= '<td>' . $e($meta['summary'] ?? '') . '</td>';
        $rows .= '<td><span class="s s-' . $e($r['scope']) . '">' . $e($r['scope']) . '</span></td>';
        $rows .= '</tr>';
        if ($detailed && !empty($meta['params'])) {
            $rows .= '<tr class="detail"><td></td><td colspan="3"><table class="ps">';
            foreach ($meta['params'] as $p) {
                $rows .= '<tr><td><code>' . $e($p['name']) . '</code></td>'
                    . '<td>' . $e($p['in'] ?? '') . '</td>'
                    . '<td>' . $e($p['type'] ?? '') . '</td>'
                    . '<td>' . (!empty($p['required']) ? '必填' : '可选') . '</td>'
                    . '<td>' . $e($p['desc'] ?? '') . '</td></tr>';
            }
            $rows .= '</table></td></tr>';
        }
    }

    $feat = '';
    foreach (($cap['features'] ?? []) as $k => $v) {
        $feat .= '<li><code>' . $e($k) . '</code>：' . ($v ? '支持' : '不支持') . '</li>';
    }

    $html = '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        . '<meta name="viewport" content="width=device-width,initial-scale=1">'
        . '<title>PBX 接口 ' . $e(pbx_version('api_version')) . '</title><style>'
        . 'body{font:14px/1.6 -apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,"PingFang SC","Microsoft YaHei",sans-serif;'
        . 'margin:0;padding:28px;color:#1f2937;background:#f8fafc}'
        . 'h1{font-size:20px;margin:0 0 6px}h2{font-size:15px;margin:26px 0 10px}'
        . '.sub{color:#6b7280;margin-bottom:18px}'
        . 'table{border-collapse:collapse;width:100%;background:#fff;border:1px solid #e5e7eb;border-radius:8px;overflow:hidden}'
        . 'th,td{text-align:left;padding:9px 12px;border-bottom:1px solid #f1f5f9;vertical-align:top}'
        . 'th{background:#f9fafb;font-weight:600;font-size:13px;color:#374151}'
        . 'code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px;background:#f3f4f6;padding:1px 5px;border-radius:4px}'
        . '.s{font-size:11px;padding:1px 7px;border-radius:10px;background:#e5e7eb;color:#374151}'
        . '.s-public{background:#dcfce7;color:#166534}.s-read{background:#dbeafe;color:#1e40af}'
        . '.s-write{background:#fef3c7;color:#92400e}.s-admin{background:#fee2e2;color:#991b1b}'
        . 'tr.detail td{padding-top:0}table.ps{border:none;background:transparent}'
        . 'table.ps td{border-bottom:1px dashed #f1f5f9;padding:4px 10px;font-size:13px}'
        . 'ul{margin:0;padding-left:20px}li{margin:3px 0}'
        . '.note{margin-top:18px;padding:12px 14px;background:#fff;border:1px solid #e5e7eb;border-radius:8px;color:#4b5563;font-size:13px}'
        . '</style></head><body>';

    $html .= '<h1>PBX 管理接口</h1>';
    $html .= '<div class="sub">版本 ' . $e(pbx_version('api_version'))
                . ' · 镜像 ' . $e(pbx_version('image_version')) . ' · 端点 ' . count($routes) . ' 个'
        . ($detailed ? '' : ' · 未认证，仅显示概览') . '</div>';

    $html .= '<h2>接口</h2><table><thead><tr><th style="width:70px">方法</th>'
        . '<th style="width:300px">路径</th><th>说明</th><th style="width:80px">权限</th></tr></thead>'
        . '<tbody>' . $rows . '</tbody></table>';

    $html .= '<h2>能力</h2><table><thead><tr><th style="width:200px">项</th><th>值</th></tr></thead><tbody>'
        . '<tr><td>api_version</td><td><code>' . $e($cap['api_version']) . '</code></td></tr>'
        . '<tr><td>sip 注册上限（每分机）</td><td><code>'
        . $e((string) ($cap['sip_policy']['max_registrations_per_extension'] ?? '?')) . '</code> 台</td></tr>'
        . '<tr><td>sip 注册租约</td><td><code>'
        . $e((string) ($cap['sip_policy']['sip_force_expires'] ?? '?')) . '</code> 秒</td></tr>'
        . '</tbody></table><ul style="margin-top:8px">' . $feat . '</ul>';

    $html .= '<div class="note">机器读请用 <code>GET /api/v1/openapi.json</code>（标准 OpenAPI 3，可直接导入 Swagger / Postman / 代码生成器）。'
        . '<br>两个文档端点<b>不需要任何特殊请求头</b>：普通 GET 即可，不按 Accept 分支，也不压缩；响应带 Content-Length（不走 chunked），HEAD 同样可用。'
        . '<br>纯文本版：<code>GET /api/v1/help.txt</code>（同内容，<code>text/plain</code>，给读不了 HTML 的客户端兜底）。'
        . '<br>认证：<code>Authorization: Bearer &lt;token&gt;</code>。开放的只有本页与 <code>help.txt</code>；<code>openapi.json</code> 要 <code>read</code> 档 token。'
        . '<br>令牌三条路：<code>POST /api/v1/token/issue</code>（admin，发长周期牌）、'
        . '<code>POST /api/v1/token/temp</code>（任何有效令牌，发短牌，挡位只能是自己的一部分、上限 30 天、到期自动失效并清理）、'
        . '<code>pbxapi token new</code>（本机）。</div>';

    $html .= '</body></html>';

    if (!headers_sent()) {
        header('Content-Type: text/html; charset=utf-8');
        header('Cache-Control: no-store');
        // 显式给长度，别让客户端去读 chunked
        header('Content-Length: ' . strlen($html));
    }
    if (strtoupper($_SERVER['REQUEST_METHOD'] ?? 'GET') !== 'HEAD') {
        echo $html;
    }
    exit;
}

/**
 * 纯文本版的帮助。
 *
 * 加它的原因不是"HTML 不好看"，是有人拿到的 help 是 200 + 0 字节 —— 服务端
 * 日志显示确实发了上万字节，问题在他们那侧的客户端/代理。给一份 text/plain、
 * 每行不超过 100 字符的版本，最笨的客户端也能读出来，省得两边互相猜。
 */
function doc_help_txt(array $args): void
{
    $routes = require PBXAPI_ROOT . '/routes.php';

    $L   = [];
    $L[] = 'PBX 管理接口 ' . pbx_version('api_version') . '  ·  镜像 ' . pbx_version('image_version');
    $L[] = '端点 ' . count($routes) . ' 个。机器读：GET /api/v1/openapi.json（需 read 档 token）。';
    $L[] = '本文件与 HTML 版均无需任何特殊请求头：普通 GET 即可，不按 Accept 分支、不压缩、带 Content-Length、HEAD 可用。';
    $L[] = '认证：Authorization: Bearer <token>。令牌可用 POST /api/v1/token/issue 签发（需 admin 档）。';
    $L[] = '临时令牌：POST /api/v1/token/temp（任何有效令牌可调）。挡位只能是自己的一部分，';
    $L[] = '默认 1 天、上限 30 天，到期自动失效，过期 30 天以上的记录每天由 cron 清掉。';
    $L[] = '注册策略：一个分机号只允许一台终端在线（第二台注册返回 403），租约强制 300 秒；';
    $L[] = '换网/换机后旧绑定最迟 5 分钟到期，新设备即可注册上。';
    $L[] = '';
    $L[] = str_repeat('-', 96);
    foreach ($routes as $r) {
        $meta = $r['meta'] ?? [];
        $L[] = sprintf('%-6s %-44s %-12s %s', $r['method'], $r['path'], '[' . $r['scope'] . ']', $meta['summary'] ?? '');
        if (!empty($meta['desc'])) {
            $txt = preg_replace('/\s+/u', ' ', (string) $meta['desc']);
            foreach (explode("\n", wordwrap($txt, 88, "\n", false)) as $ln) {
                $L[] = '       ' . $ln;
            }
        }
    }
    $L[] = str_repeat('-', 96);
    $L[] = '';
    $L[] = '录音字段口径：';
    $L[] = '  has_recording=false 时，rec_bytes 与 rec_format 恒为 null（字段一定出现，';
    $L[] = '  不省略、不是 0、不是空串）。对应 /cdr/{uuid} 的 recording 块为';
    $L[] = '  available:false, state:"not_ready", duration:null。';
    $L[] = '  样例（本机真实数据）：';
    $L[] = '    GET /api/v1/cdr?limit=500 里能找到';
    $L[] = '    {"uuid":"99a39599-4b5a-4a35-b44a-fe24ffd1f0d0","from":"1001",';
    $L[] = '     "to":"1006","cause":"UNALLOCATED_NUMBER","has_recording":false,';
    $L[] = '     "rec_bytes":null,"rec_format":null}';
    $L[] = '';
    $L[] = '录音时长：recording.duration 是音频实际秒数（含振铃），duration_source 说明来源';
    $L[] = '（audio=从文件算 / cdr=退回话单 billsec / null=都不可用）。它与话单 billsec';
    $L[] = '（接通到挂断）本来就不相等，画播放进度用 duration，算通话时长用 billsec。';
    $L[] = '';

    $body = implode("\n", $L) . "\n";

    if (!headers_sent()) {
        header('Content-Type: text/plain; charset=utf-8');
        header('Cache-Control: no-store');
        header('Content-Length: ' . strlen($body));
    }
    if (strtoupper($_SERVER['REQUEST_METHOD'] ?? 'GET') !== 'HEAD') {
        echo $body;
    }
    exit;
}
