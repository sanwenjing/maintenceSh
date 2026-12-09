<?php
/**
 * 路由表 —— 全系统唯一真相源。
 *
 * 分发、openapi.json、help 页面全部从这张表渲染。
 * 元数据写错等于给了对方一个假契约，所以 index.php 启动时会做一致性自检。
 *
 * scope: public（无需 token）/ read / write / admin
 */
declare(strict_types=1);

return [

    // ---------- 探针 ----------
    [
        'method' => 'GET', 'path' => '/api/v1/ping', 'scope' => 'public', 'handler' => 'sys_ping',
        'meta' => [
            'summary' => '存活探针',
            'desc'    => '不查库。回答三件事：服务在不在、FreeSWITCH 在不在、这个实例是什么版本以及部署是否完整（runtime 里有 NET_ADMIN 与网络模式）。',
            'params'  => [],
            'returns' => ['api_version' => 'string', 'image_version' => 'string', 'image_commit' => 'string', 'image_built_at' => 'string', 'freeswitch_version' => 'string', 'fusionpbx_version' => 'string', 'runtime' => 'object', 'fs_up' => 'bool', 'caller_ip' => 'string'],
            'example' => ['response' => ['ok' => true, 'caller_ip' => '203.0.113.9', 'data' => ['api_version' => '2.0.1', 'image_version' => '0.68', 'image_commit' => '6796793', 'image_built_at' => '2026-12-06T20:44:53+08:00', 'freeswitch_version' => '1.10.12', 'fusionpbx_version' => '5.6.5', 'fs_up' => true, 'runtime' => ['net' => 'host', 'net_admin' => true]]]],
        ],
    ],
    [
        'method' => 'GET', 'path' => '/api/v1/status', 'scope' => 'read', 'handler' => 'sys_status',
        'meta' => [
            'summary' => '系统概览',
            'desc'    => 'FreeSWITCH 状态、运行时长、并发、分机数、磁盘占用。',
            'params'  => [],
            'returns' => ['fs_up' => 'bool', 'uptime' => 'string', 'calls' => 'int', 'extensions' => 'int', 'disk' => 'string'],
        ],
    ],

    // ---------- 分机 ----------
    [
        'method' => 'GET', 'path' => '/api/v1/extensions', 'scope' => 'read', 'handler' => 'ext_index',
        'meta' => [
            'summary' => '分机列表',
            'desc'    => '号、名称、启用状态、是否在线注册、最近注册 IP 与时间。不含密码。',
            'params'  => [
                ['name' => 'kw', 'in' => 'query', 'type' => 'string', 'required' => false, 'desc' => '按号码或名称模糊查'],
            ],
            'returns' => ['items' => 'array', 'total' => 'int'],
        ],
    ],
    [
        'method' => 'GET', 'path' => '/api/v1/extensions/{ext}', 'scope' => 'read', 'handler' => 'ext_show',
        'meta' => [
            'summary' => '单个分机详情',
            'params'  => [['name' => 'ext', 'in' => 'path', 'type' => 'string', 'required' => true, 'desc' => '分机号']],
            'returns' => ['ext' => 'string', 'name' => 'string', 'enabled' => 'bool', 'registered' => 'bool'],
        ],
    ],
    [
        'method' => 'POST', 'path' => '/api/v1/extensions', 'scope' => 'write', 'handler' => 'ext_create',
        'meta' => [
            'summary' => '新建分机',
            'desc'    => '事务性建全分机本体、语音信箱，并重建配置。返回生成的密码（仅此一次）。',
            'params'  => [
                ['name' => 'ext', 'in' => 'body', 'type' => 'string', 'required' => true, 'desc' => '分机号，3-6 位数字'],
                ['name' => 'name', 'in' => 'body', 'type' => 'string', 'required' => false, 'desc' => '显示名'],
                ['name' => 'password', 'in' => 'body', 'type' => 'string', 'required' => false, 'desc' => '不传则按策略生成'],
                ['name' => 'voicemail', 'in' => 'body', 'type' => 'bool', 'required' => false, 'desc' => '是否开语音信箱，默认 true'],
                ['name' => 'enabled', 'in' => 'body', 'type' => 'bool', 'required' => false, 'desc' => '默认 true'],
            ],
            'returns' => ['ext' => 'string', 'password' => 'string', 'created' => 'bool'],
        ],
    ],
    [
        'method' => 'PUT', 'path' => '/api/v1/extensions/{ext}', 'scope' => 'write', 'handler' => 'ext_update',
        'meta' => [
            'summary' => '修改分机',
            'desc'    => '只改传入的字段：name / voicemail / enabled / call_timeout。',
            'params'  => [['name' => 'ext', 'in' => 'path', 'type' => 'string', 'required' => true, 'desc' => '分机号']],
            'returns' => ['ext' => 'string', 'updated' => 'array'],
        ],
    ],
    [
        'method' => 'DELETE', 'path' => '/api/v1/extensions/{ext}', 'scope' => 'write', 'handler' => 'ext_delete',
        'meta' => [
            'summary' => '删除分机',
            'desc'    => '同时删除其语音信箱，并重建配置。',
            'params'  => [['name' => 'ext', 'in' => 'path', 'type' => 'string', 'required' => true, 'desc' => '分机号']],
            'returns' => ['ext' => 'string', 'deleted' => 'bool'],
        ],
    ],
    [
        'method' => 'POST', 'path' => '/api/v1/extensions/{ext}/password', 'scope' => 'write', 'handler' => 'ext_password',
        'meta' => [
            'summary' => '改分机密码',
            'desc'    => '不传 password 则按策略生成 20 位。返回明文（仅此一次），二维码由前端画。',
            'params'  => [
                ['name' => 'ext', 'in' => 'path', 'type' => 'string', 'required' => true, 'desc' => '分机号'],
                ['name' => 'password', 'in' => 'body', 'type' => 'string', 'required' => false, 'desc' => '指定密码，需通过强度校验'],
            ],
            'returns' => ['ext' => 'string', 'password' => 'string', 'generated' => 'bool'],
        ],
    ],
    [
        'method' => 'POST', 'path' => '/api/v1/extensions/{ext}/enabled', 'scope' => 'write', 'handler' => 'ext_enabled',
        'meta' => [
            'summary' => '启用 / 停用分机',
            'desc'    => '停用会立即踢下线（重建配置后注册失效）。',
            'params'  => [
                ['name' => 'ext', 'in' => 'path', 'type' => 'string', 'required' => true, 'desc' => '分机号'],
                ['name' => 'enabled', 'in' => 'body', 'type' => 'bool', 'required' => true, 'desc' => 'true 启用 / false 停用'],
            ],
            'returns' => ['ext' => 'string', 'enabled' => 'bool'],
        ],
    ],

    // ---------- 注册 ----------
    [
        'method' => 'GET', 'path' => '/api/v1/registrations', 'scope' => 'read', 'handler' => 'reg_index',
        'meta' => [
            'summary' => '当前在线注册',
            'desc'    => '等同 sofia status profile reg，解析成结构化列表。',
            'params'  => [],
            'returns' => ['items' => 'array', 'total' => 'int'],
        ],
    ],

    // ---------- 话单 ----------
    [
        'method' => 'GET', 'path' => '/api/v1/cdr', 'scope' => 'read', 'handler' => 'cdr_index',
        'meta' => [
            'summary' => '通话记录',
            'params'  => [
                ['name' => 'from', 'in' => 'query', 'type' => 'date', 'required' => false, 'desc' => '起始日期 YYYY-MM-DD'],
                ['name' => 'to', 'in' => 'query', 'type' => 'date', 'required' => false, 'desc' => '结束日期 YYYY-MM-DD'],
                ['name' => 'ext', 'in' => 'query', 'type' => 'string', 'required' => false, 'desc' => '只看这个分机（主叫或被叫）'],
                ['name' => 'direction', 'in' => 'query', 'type' => 'string', 'required' => false, 'desc' => 'inbound / outbound / local'],
                ['name' => 'limit', 'in' => 'query', 'type' => 'int', 'required' => false, 'desc' => '默认 50，上限 500'],
            ],
            'returns' => ['items' => 'array', 'total' => 'int',
                          'items[].has_recording' => 'bool',
                          'items[].rec_bytes'     => 'int|null',
                          'items[].rec_format'    => 'string|null'],
        ],
    ],
    [
        'method' => 'GET', 'path' => '/api/v1/cdr/{uuid}', 'scope' => 'read', 'handler' => 'cdr_show',
        'meta' => [
            'summary' => '单条话单 + 录音可用性',
            'desc'    => '按通话记录里的 uuid 取一条话单，并告诉你这通电话有没有录音、什么格式、多大、多长。不会因为没录音而报错，看 recording.available。recording.duration 是音频实际秒数（从文件算出来的），另给 duration_source 说明来源：audio=从音频算、cdr=退回话单 billsec、null=都不可用；不要用 duration 以外的话单字段去估录音长度。',
            'params'  => [
                ['name' => 'uuid', 'in' => 'path', 'type' => 'string', 'required' => true, 'desc' => '话单 uuid（同 GET /api/v1/cdr 返回的 uuid）'],
            ],
            'returns' => ['uuid' => 'string', 'direction' => 'string', 'from' => 'string', 'to' => 'string', 'start' => 'string', 'answer' => 'string', 'end' => 'string', 'duration' => 'int', 'billsec' => 'int', 'recording' => 'object'],
        ],
    ],
    [
        'method' => 'GET', 'path' => '/api/v1/cdr/{uuid}/recording', 'scope' => 'recording', 'handler' => 'cdr_recording',
        'meta' => [
            'summary' => '下载通话录音（直接返回音频流）',
            'desc'    => '返回音频流本身，Content-Type 取自实际文件（本机为 audio/mpeg）。支持 Range 断点续传（206）。加 ?download=1 强制作为附件下载。没录音返回 404 not_ready，不要当成空文件。',
            'params'  => [
                ['name' => 'uuid', 'in' => 'path', 'type' => 'string', 'required' => true, 'desc' => '话单 uuid'],
                ['name' => 'download', 'in' => 'query', 'type' => 'bool', 'required' => false, 'desc' => '1 = 作为附件下载，默认内联'],
            ],
            'returns' => ['binary' => 'audio/mpeg'],
        ],
    ],
    [
        'method' => 'POST', 'path' => '/api/v1/cdr/{uuid}/recording/link', 'scope' => 'recording', 'handler' => 'cdr_recording_link',
        'meta' => [
            'summary' => '换一条录音签名短链',
            'desc'    => '生成一条带过期时间的签名地址，拿到后无需任何请求头即可在浏览器/播放器里直接打开。有效期内可重复使用，过期或篡改返回 403。落地地址同样认 download=1（该参数不参与签名，改它不会让链接失效）：要附件下载就在短链后面加 &download=1。',
            'params'  => [
                ['name' => 'uuid', 'in' => 'path', 'type' => 'string', 'required' => true, 'desc' => '话单 uuid'],
                ['name' => 'ttl', 'in' => 'query', 'type' => 'int', 'required' => false, 'desc' => '有效期秒数，默认 300，范围 60-3600'],
            ],
            'returns' => ['uuid' => 'string', 'url' => 'string', 'expires_at' => 'int', 'ttl' => 'int', 'recording' => 'object'],
        ],
    ],
    [
        'method' => 'GET', 'path' => '/api/v1/recording/{uuid}', 'scope' => 'public', 'handler' => 'cdr_recording_signed',
        'meta' => [
            'summary' => '签名短链的落地地址（无需 token）',
            'desc'    => '由 recording/link 生成，靠 exp + sig 校验。不要手工拼这个地址。支持追加 download=1 强制作为附件下载；download 不参与签名，加它不影响校验。',
            'params'  => [
                ['name' => 'uuid', 'in' => 'path', 'type' => 'string', 'required' => true, 'desc' => '话单 uuid'],
                ['name' => 'exp', 'in' => 'query', 'type' => 'int', 'required' => true, 'desc' => '过期时间戳'],
                ['name' => 'sig', 'in' => 'query', 'type' => 'string', 'required' => true, 'desc' => 'HMAC-SHA256 签名'],
            ],
            'returns' => ['binary' => 'audio/mpeg'],
        ],
    ],

    // ---------- 短信 ----------
    [
        'method' => 'GET', 'path' => '/api/v1/sms', 'scope' => 'read', 'handler' => 'sms_index',
        'meta' => [
            'summary' => '短信记录',
            'desc'    => '只记文字短信的正文；图片/语音/文件只有一行元数据（recorded=false、text 为空）。送达回执不入库。默认保留 30 天。',
            'params'  => [
                ['name' => 'from', 'in' => 'query', 'type' => 'date', 'required' => false, 'desc' => '起始日期 YYYY-MM-DD'],
                ['name' => 'to', 'in' => 'query', 'type' => 'date', 'required' => false, 'desc' => '结束日期 YYYY-MM-DD'],
                ['name' => 'ext', 'in' => 'query', 'type' => 'string', 'required' => false, 'desc' => '只看这个分机（主叫或被叫）'],
                ['name' => 'kw', 'in' => 'query', 'type' => 'string', 'required' => false, 'desc' => '正文关键字'],
                ['name' => 'only_text', 'in' => 'query', 'type' => 'bool', 'required' => false, 'desc' => '只要带正文的'],
                ['name' => 'limit', 'in' => 'query', 'type' => 'int', 'required' => false, 'desc' => '默认 50，上限 500'],
            ],
            'returns' => ['items' => 'array', 'total' => 'int'],
        ],
    ],

    // ---------- 安全 ----------
    [
        'method' => 'GET', 'path' => '/api/v1/security/summary', 'scope' => 'read', 'handler' => 'sec_summary',
        'meta' => [
            'summary' => '安全概览',
            'desc'    => '近 N 小时失败认证次数、Top 来源 IP、零秒呼叫数。给 AI 做判断的入口。',
            'params'  => [['name' => 'hours', 'in' => 'query', 'type' => 'int', 'required' => false, 'desc' => '默认 24']],
            'returns' => ['failed_auth' => 'int', 'top_ips' => 'array', 'zero_bill' => 'int'],
        ],
    ],
    [
        'method' => 'GET', 'path' => '/api/v1/security/events', 'scope' => 'read', 'handler' => 'sec_events',
        'meta' => [
            'summary' => '认证失败事件流',
            'desc'    => '给的是行为序列而不是计数：同一 IP 换很多账号、间隔规律 = 撞库。判断在 Host。',
            'params'  => [['name' => 'limit', 'in' => 'query', 'type' => 'int', 'required' => false, 'desc' => '默认 100，上限 500']],
            'returns' => ['items' => 'array'],
        ],
    ],

    // ---------- 封禁 ----------
    [
        'method' => 'GET', 'path' => '/api/v1/blocklist', 'scope' => 'read', 'handler' => 'bl_index',
        'meta' => [
            'summary' => '当前封禁名单',
            'desc'    => '以内核链为准：先与 data/blocklist.json 对账，链上已无记录的会被清掉，所以看到的永远是真正在封的地址。容器重启后内核规则清空，记账随之对账删除。',
            'params'  => [],
            'returns' => ['items' => 'array', 'total' => 'int', 'cap' => 'int'],
        ],
    ],
    [
        'method' => 'GET', 'path' => '/api/v1/blocklist/stats', 'scope' => 'read', 'handler' => 'bl_stats',
        'meta' => [
            'summary' => '封禁效果曲线',
            'desc'    => '每分钟一个点，全是增量不是累计：hit 是内核 AIP_BLOCK 链这一分钟丢掉多少包（门外），invite 是这一分钟进到 FreeSWITCH 的 INVITE（门内），auth 是其中被 401 挡回的。两边对照才有意义：hit 在涨而 invite 不涨，说明封禁真在起作用；两个一起降，多半是攻击自己停了，别记成功劳。',
            'params'  => [['name' => 'window', 'in' => 'query', 'type' => 'string', 'required' => false, 'desc' => '1h / 6h / 24h，默认 1h']],
            'returns' => ['window' => 'string', 'bucket' => 'int', 'series' => 'array', 'summary' => 'object'],
        ],
    ],
    [
        'method' => 'POST', 'path' => '/api/v1/blocklist', 'scope' => 'write', 'handler' => 'bl_create',
        'meta' => [
            'summary' => '封禁一个来源',
            'desc'    => '写入内核 iptables 链 AIP_BLOCK：只丢 5060/5080 信令、不丢 RTP，误封时通话不受影响。带过期时间，默认 5 分钟，允许 300-86400 秒；重复封同一地址等于续期。',
            'params'  => [
                ['name' => 'ip', 'in' => 'body', 'type' => 'string', 'required' => true, 'desc' => '来源地址'],
                ['name' => 'ttl', 'in' => 'body', 'type' => 'int', 'required' => false, 'desc' => '秒，默认 300，范围 300-86400'],
                ['name' => 'reason', 'in' => 'body', 'type' => 'string', 'required' => false, 'desc' => '封禁原因，列表里会回显'],
            ],
            'returns' => ['ip' => 'string', 'ttl' => 'int', 'expire' => 'int', 'refresh' => 'bool'],
        ],
    ],
    [
        'method' => 'DELETE', 'path' => '/api/v1/blocklist/{ip}', 'scope' => 'write', 'handler' => 'bl_delete',
        'meta' => [
            'summary' => '解封',
            'desc'    => '幂等：本来就不在名单里也返回成功。用于人工撤销自动处置。',
            'params'  => [['name' => 'ip', 'in' => 'path', 'type' => 'string', 'required' => true, 'desc' => '来源地址']],
            'returns' => ['ip' => 'string', 'removed' => 'bool'],
        ],
    ],

    // ---------- token 自身 ----------
    [
        'method' => 'GET', 'path' => '/api/v1/token/status', 'scope' => 'read', 'handler' => 'tok_status',
        'meta' => [
            'summary' => '当前 token 状态',
            'desc'    => '剩余天数由 PBX 时钟算。needs_rotate 为真就该调 rotate。',
            'params'  => [],
            'returns' => ['name' => 'string', 'scope' => 'array', 'expires' => 'int', 'days_left' => 'int', 'needs_rotate' => 'bool'],
        ],
    ],
    [
        'method' => 'POST', 'path' => '/api/v1/token/rotate', 'scope' => 'read', 'handler' => 'tok_rotate',
        'meta' => [
            'summary' => '续期 token',
            'desc'    => '用当前 token 换一把新的，新 token 默认继承原 scope；可用 ?scope=read,recording 指定更小的集合，但只能收窄不能新增（想加 recording 挡必须在本机用 pbxapi token new 另签一把）。旧 token 进入 7 天宽限期后强制失效。宽限期内可重复调用。',
            'params'  => [],
            'returns' => ['token' => 'string', 'expires' => 'int', 'grace_until' => 'int'],
        ],
    ],

    // ---------- 诊断 ----------
    // 只做固定的几个动作，变量只有分机号：不给"跑命令"的口子。
    [
        'method' => 'GET', 'path' => '/api/v1/diag/health', 'scope' => 'read', 'handler' => 'diag_health',
        'meta' => [
            'summary' => '单台设备的注册体检',
            'desc'    => '一次回答：internal profile 在不在跑、这台设备注册了没有、Contact 的 IP 与端口、剩余有效期、OPTIONS 探活结果、近两小时的注册事件计数，并给一个 verdict 和中文 hints。verdict 只取七种：ok / not_registered / auth_loop / auth_failed / never_seen / stale_registration / profile_down。',
            'params'  => [
                ['name' => 'ext', 'in' => 'query', 'type' => 'string', 'required' => true, 'desc' => '分机号，2-6 位数字'],
            ],
            'returns' => ['ext' => 'string', 'registered' => 'bool', 'profile' => 'object', 'contact' => 'string', 'ip' => 'string', 'port' => 'int', 'expires_in' => 'int', 'ping_status' => 'string', 'events_2h' => 'object', 'verdict' => 'string', 'hints' => 'array'],
        ],
    ],
    [
        'method' => 'GET', 'path' => '/api/v1/diag/events', 'scope' => 'read', 'handler' => 'diag_events',
        'meta' => [
            'summary' => '某台设备的注册事件流',
            'desc'    => '从 freeswitch.log 按分机号过滤，解析成结构化事件（时间 / 级别 / 类型 / 清洗过的原文），密码、nonce、Authorization 一律打码，不返回原始日志行。type：auth_challenge / auth_challenge_invite / register_failed / registered / unregistered / bad_password / unknown_user / reg / other。',
            'params'  => [
                ['name' => 'ext', 'in' => 'query', 'type' => 'string', 'required' => true, 'desc' => '分机号，2-6 位数字'],
                ['name' => 'minutes', 'in' => 'query', 'type' => 'int', 'required' => false, 'desc' => '回看多少分钟，默认 30，上限 1440'],
                ['name' => 'limit', 'in' => 'query', 'type' => 'int', 'required' => false, 'desc' => '最多返回多少条，默认 50，上限 200'],
            ],
            'returns' => ['items' => 'array', 'total' => 'int', 'shown' => 'int'],
        ],
    ],
    [
        'method' => 'POST', 'path' => '/api/v1/diag/reregister/{ext}', 'scope' => 'diag', 'handler' => 'diag_reregister',
        'meta' => [
            'summary' => '让设备自己重注册',
            'desc'    => '向该分机当前 Contact 发 check-sync NOTIFY 并清掉旧注册（sofia flush_inbound_reg）。reboot=true 时带 reboot 标记，话机会重启后再注册。设备必须当前在线，否则 409 not_registered。这是写动作，单独需要 diag scope。',
            'params'  => [
                ['name' => 'ext', 'in' => 'path', 'type' => 'string', 'required' => true, 'desc' => '分机号，2-6 位数字'],
                ['name' => 'reboot', 'in' => 'body', 'type' => 'bool', 'required' => false, 'desc' => 'true=让设备重启后再注册，默认 false'],
            ],
            'returns' => ['ext' => 'string', 'reboot' => 'bool', 'notify_sent' => 'bool', 'detail' => 'string'],
        ],
    ],

    // ---------- 自描述 ----------
    [
        'method' => 'GET', 'path' => '/api/v1/openapi.json', 'scope' => 'read', 'handler' => 'doc_openapi',
        'meta' => [
            'summary' => 'OpenAPI 3 规格',
            'desc'    => '机器读。第三方平台直接吃这个就能生成客户端。',
            'params'  => [],
            'returns' => ['openapi' => 'string', 'paths' => 'object'],
        ],
    ],
    [
        'method' => 'GET', 'path' => '/api/v1/help', 'scope' => 'public', 'handler' => 'doc_help',
        'meta' => [
            'summary' => '接口帮助（人读）',
            'desc'    => '同一份元数据的 HTML 视图。不带 token 时只列接口名与版本。',
            'params'  => [],
            'returns' => ['html' => 'string'],
        ],
    ],
];
