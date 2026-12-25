"""接口文档：跟服务一起发，从这张表生成，不手写第二份。

改接口就改这里的表，/docs 和 /openapi.json 一起变，不会出现"文档说能调、实际 404"。
"""

# (方法, 路径, 要钥匙, 一句话, 请求示例, 返回示例)
API = [
    ("GET", "/health", False, "活着没", "", "ok"),
    ("GET", "/status", False, "运行状态（扁平对象，没有信封）", "",
     '{"voice":"小丽","ext":"1004","registered":true,"reg_status":"OK","calls":0,'
     '"tasks_pending":0,"state":"idle","queue":0,"queue_max":3,'
     '"last_call_at":1796561411}'),
    ("GET", "/tasks", True, "待办清单（裸数组，没有信封）", "",
     '[{"id":"T030","status":"done","text":"…","due_at":"…","result":"…"}]'),
    ("GET", "/model", True,
     "模型准入检查：真发一个必须调工具的问题，看它能不能返回合法的 tool_calls。"
     "不合格的模型不允许上岗。同时报出当前工具表与工具模式是否打开",
     '', '{"tool_mode":true,"model":"…","tools":["what_time"],"ok":true,"detail":"能调工具（what_time）"}'),
    ("POST", "/tasks", True, "记一条待办；到点它会自己打电话或发短信",
     '{"text":"下午三点提醒我给物业打电话","to":"1001"}',
     '{"id":"T031","status":"pending","due_at":"2026-12-06 15:00:00"}'),
    ("POST", "/tasks/done", True, "手动把一条待办标成办完",
     '{"id":"T031","result":"我办完了"}', '{"ok":true}'),
    ("POST", "/reload", True, "自己重启一下（改结构代码后用；通话中拒绝，加 ?force=1 强来）",
     '{"force": false}', '{"ok":true,"data":{"restarting":true}}'),
    ("POST", "/message", True,
     "发一条消息。type=text 文字；type=file 只收下载地址（字节收件终端自取，我们不存）；"
     "type=forward 把库里收到的一条原件（语音条/图片）转给指定分机。不限每人条数，"
     "只有防循环：同内容 60 秒内第 3 次回 409 loop_detected",
     '{"to":"1001","text":"快递到了"}\n{"to":"1001","type":"file","url":"https://…/a.wav","name":"a.wav"}\n'
     '{"to":"1001","type":"forward","from":"12"}',
     '{"ok":true,"data":{"message_id":"m_1a2b3c4d","to":"1001","text":"…",'
     '"chars":11,"truncated":false,"ok":true,"status":"200","parts":1}}'),
    ("GET", "/message/m_1a2b3c4d", True, "查一条短信发出去没有", "",
     '{"ok":true,"data":{"message_id":"m_1a2b3c4d","ok":true,"status":"200"}}'),
    ("GET", "/confirmations", True, "回执短信（裸数组，没有信封）",
     "", '[{"task":"T031","body":"…"}]'),
    ("GET", "/jobs", True, "通话记录：谁打给谁、多久、整段转写、录音地址、当时说了什么、收到的按键",
     "", '{"ok":true,"data":{"items":[{"job_id":"j_43ee76fc","duration":53,'
     '"text":"请求里让说的事","spoken":"接通后真正念出来的第一句",'
     '"answered_by":"human|announcement|voicemail","notified":true,'
     '"dtmf":["1","9"],"dtmf_at":[1766300000,1766300007],'
     '"transcript":"…","audio_url":"/jobs/j_43ee76fc/audio"}],'
     '"total":1,"limit":50,"offset":0}}'),
    ("GET", "/persons", True, "认得的联系人", "", '{"ok":true,"data":[{"id":"p_1001","name":"王辉"}]}'),
    ("GET", "/profile?id=p_1001", True, "某个人的档案（称呼、偏好、作息）", "",
     '{"ok":true,"data":{"name":"王辉","prompt_block":"…"}}'),
    ("POST", "/call", True, "现在就打一通电话",
     '{"to":"1001","text":"十点有个会，别忘了","priority":"normal"}',
     '{"queued":false}'),
    ("POST", "/notify", True, "系统通知：先过策略再打，比 /call 严",
     '{"to":"1001","text":"服务器重启完了"}', '{"ok":true,"data":{"job_id":"j_…"}}'),
    ("POST", "/tts", True, "把一段文字合成语音，直接拿到 wav",
     '{"text":"到点了，该吃药了"}', "<二进制 wav>"),
    ("POST", "/asr", True, "上传音频，转成文字（multipart，字段 file）", "file=@a.wav",
     '{"text":"下午三点提醒我"}'),
    ("POST", "/skills/share", True, "把一样本事寄给另一个机器人",
     '{"name":"gold_price","to":"1005"}', '{"ok":true,"parts":1}'),
    ("GET", "/hooks", True, "看登记过的回调地址（不含 secret）", "",
     '{"ok":true,"data":[{"id":"h123456","url":"…","events":["call.ended"]}]}'),
    ("POST", "/hooks", True, "登记一个回调地址；先验活，验不过不登记",
     '{"url":"http://192.168.31.50:8080/hook","events":["call.ended","message.left"]}',
     '{"ok":true,"id":"h123456","secret":"只显示这一次"}'),
    ("DELETE", "/hooks?id=h123456", True, "删掉一个回调", "", '{"ok":true}'),
    ("GET", "/groom?id=p_1001&dry=1", True,
     "让它自己清一遍记忆：降级听岔的、丢掉不是人话的；dry=1 只看不动", "",
     '{"ok":true,"data":{"checked":8,"demote":[{"key":"rule_x","why":"…"}],"discard":[]}}'),
    ("GET", "/docs", False, "这页文档", "", "HTML"),
    ("GET", "/openapi.json", False, "机器可读的接口描述", "", "OpenAPI 3"),
]

HOOK_DOC = """
<h3>回调（可选，不登记就什么都不发）</h3>
<p>登记成功后，我们会往你的地址 POST 一段 JSON，带三个头：</p>
<pre>X-Timestamp: 1796522869
X-Signature: hmac_sha256(secret, "&lt;timestamp&gt;.&lt;body&gt;")</pre>
<p>验签：拿到原始 body，用登记时给的 secret 拼 <code>timestamp + "." + body</code> 算 HMAC-SHA256，
和 <code>X-Signature</code> 比。timestamp 超过五分钟就丢，防重放。</p>
<p>投递是后台排队发的：5 秒超时，失败按 1 分钟 / 5 分钟 / 30 分钟重试三次，
连续失败二十次自动停用。</p>
<p><b>地址必须是机器人自己够得着的地址。</b>不要填经过反向代理、网关改写之后只在浏览器里
能打开的地址，也不要填 localhost、内网穿透后台、带登录态的管理页——那些机器人访问不到，
登记就会验活失败。填之前用同网段的机器 curl 一次，能拿到响应再登记。</p>
<p>事件与字段：</p>
<pre>call.ended   {robot,to,call_id,reason,duration,transcript:[{who,text}]}
message.left {robot,from,text,task_id}          电话里交代下来的一件事
task.done    {robot,task_id,text,result,due_at}  到点办完（打了电话或发了短信）</pre>
"""


def page(title, server=""):
    rows = []
    for m, p, k, d, req, resp in API:
        rows.append(
            "<tr><td><code>%s</code></td><td><code>%s</code></td><td>%s</td>"
            "<td>%s</td><td><pre>%s</pre></td><td><pre>%s</pre></td></tr>"
            % (m, p, "要" if k else "不要", d,
               (req or "").replace("<", "&lt;"), (resp or "").replace("<", "&lt;")))
    return """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>%(t)s 接口文档</title>
<style>
body{font-family:-apple-system,"Segoe UI",sans-serif;max-width:1100px;margin:32px auto;padding:0 16px;color:#222;line-height:1.6}
table{border-collapse:collapse;width:100%%;font-size:13px}
td,th{border-bottom:1px solid #eee;padding:8px;vertical-align:top;text-align:left}
pre{background:#f6f8fa;padding:6px;border-radius:4px;overflow:auto;margin:0;font-size:12px}
code{font-family:ui-monospace,Consolas,monospace}
h3{margin-top:28px}
.note{background:#fff8e1;border-left:4px solid #f0ad4e;padding:8px 12px}
</style></head><body>
<h2>%(t)s 接口文档</h2>
<p>服务地址 <code>%(s)s</code>。要钥匙的接口带 <code>Authorization: Bearer &lt;api_key&gt;</code>，
钥匙在数据目录的 <code>api_key</code> 文件里。</p>
<div class="note">这是内网服务，请只在内网调用；回调地址也必须填机器人自己访问得到的地址。</div>
<p><b>信封约定（照实写在下面每一行）：</b>新接口一律 <code>{"ok":true,"data":…}</code>；
<code>/status</code> 是历史遗留，返回扁平对象；<code>/tasks</code>、<code>/confirmations</code>
是历史遗留，返回裸数组。这三处为兼容已有调用方不改，文档按真实结构写。
<code>last_call_at</code> 是<b>秒</b>级 Unix 时间戳（不是毫秒）。</p>
<table><tr><th>方法</th><th>路径</th><th>要钥匙</th><th>干什么</th><th>请求</th><th>返回</th></tr>
%(r)s</table>
%(h)s
</body></html>""" % {"t": title, "s": server, "r": "\n".join(rows), "h": HOOK_DOC}


def openapi():
    paths = {}
    for m, p, k, d, req, resp in API:
        if p in ("/docs", "/openapi.json"):
            continue
        path = p.split("?")[0]
        paths.setdefault(path, {})[m.lower()] = {
            "summary": d,
            "responses": {"200": {"description": "ok"}},
            **({"security": [{"bearer": []}]} if k else {}),
        }
    return {
        "openapi": "3.0.3",
        "info": {"title": "fs-voice 电话机器人接口", "version": "1.0"},
        "servers": [{"url": "/"}],
        "components": {"securitySchemes": {
            "bearer": {"type": "http", "scheme": "bearer"}}},
        "paths": paths,
    }
