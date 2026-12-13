#!/usr/bin/env python3
"""构建站的页面：登录、首启设密码、恢复、密钥管理、改密、接口文档。

只负责把数据画成 HTML；数据由 server.py 传进来，这里不读磁盘。
所有动态值都过 html.escape。
"""
import html
import time

CSS = """
:root{--fg:#1c1f23;--mut:#6b7280;--line:#e5e7eb;--acc:#1668dc;--bg:#fff}
*{box-sizing:border-box}
body{margin:0;font:15px/1.65 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;color:var(--fg);background:#f7f8fa}
header{background:var(--bg);border-bottom:1px solid var(--line);padding:16px 24px;display:flex;gap:16px;align-items:center;flex-wrap:wrap}
header .t{font-size:18px;font-weight:650}
header .sp{flex:1}
header a{color:var(--mut);text-decoration:none;font-size:13.5px}
header a:hover{color:var(--acc)}
header .links{display:flex;gap:14px;align-items:center;flex-wrap:wrap}
header .who{color:var(--fg);font-size:13.5px;border-left:1px solid var(--line);padding-left:14px}
main{max-width:980px;margin:22px auto 60px;padding:0 20px}
.card{background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:18px 20px;margin-bottom:16px}
.card h2{margin:0 0 6px;font-size:15px;font-weight:650}
.hint{color:var(--mut);font-size:13px;margin:0 0 12px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px}
.fld label{display:block;font-size:12.5px;color:var(--mut);margin-bottom:4px}
.fld input,.fld select{width:100%;padding:9px 10px;border:1px solid var(--line);border-radius:8px;font-size:14px;font-family:inherit;background:#fff}
.fld input:focus{outline:none;border-color:var(--acc);box-shadow:0 0 0 3px rgba(22,104,220,.12)}
button{background:var(--acc);color:#fff;border:0;border-radius:8px;padding:10px 18px;font-size:14.5px;cursor:pointer}
button:disabled{background:#9ca3af}
.btn2{background:#fff;color:var(--fg);border:1px solid var(--line);border-radius:8px;padding:7px 12px;font-size:13px;cursor:pointer}
.btn2:hover{border-color:#c7d2fe;background:#fafbff}
.btn2.mini{padding:4px 9px;font-size:12.5px}
.base{font-family:ui-monospace,Consolas,monospace;font-size:13px;background:#0f172a;color:#d1e0ff;padding:12px;border-radius:8px;word-break:break-all}
.msg{border-radius:8px;padding:10px 12px;font-size:13.5px;margin-bottom:14px}
.msg.ok{background:#ecfdf5;border:1px solid #a7f3d0;color:#065f46}
.msg.bad{background:#fef2f2;border:1px solid #fecaca;color:#991b1b}
table{width:100%;border-collapse:collapse;font-size:13.5px}
th,td{text-align:left;padding:8px 6px;border-bottom:1px solid var(--line);vertical-align:middle}
th{color:var(--mut);font-weight:500;font-size:12.5px}
td.mono,.mono{font-family:ui-monospace,Consolas,monospace;font-size:12.5px}
.st{font-size:12px;border-radius:6px;padding:1px 7px;border:1px solid var(--line);color:var(--mut)}
.st.ok{color:#065f46;background:#ecfdf5;border-color:#a7f3d0}
.st.warn{color:#92400e;background:#fffbeb;border-color:#fcd34d}
.st.bad{color:#991b1b;background:#fef2f2;border-color:#fecaca}
a{color:var(--acc)}
@media(max-width:640px){table{font-size:12.5px}td,th{padding:6px 4px}}
"""


def _esc(v):
    return html.escape("" if v is None else str(v))


# 由 server.py 注入：返回 {"keys":…, "jobs":…, "audit":…}。页面不自己读磁盘。
KEYS_PROVIDER = None


def nav_html(active=""):
    """返回 header 里的一段，不含 <header> 本身：主页面直接嵌，独立页由 page() 包。"""
    links = [("/", "构建"), ("/admin/keys", "密钥管理"), ("/api-doc", "接口文档"),
             ("/admin/username", "修改用户名"), ("/admin/password", "修改密码")]
    out = []
    for href, label in links:
        cls = ' style="color:#1668dc;font-weight:600"' if href == active else ""
        out.append('<a href="%s"%s>%s</a>' % (href, cls, label))
    out.append(
        '<form method="post" action="/logout" style="display:inline;margin:0">'
        '<button class="btn2 mini" type="submit">退出</button></form>')
    return ('<span style="flex:1"></span><span class="links">' + "".join(out)
            + '</span><span class="who">admin</span>')


def page(nav, title, inner, bare=False):
    head = ("<header>%s</header>" % nav) if (nav and not bare) else ""
    return ("<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>%s · 玩客云固件构建站</title><style>%s</style></head><body>%s"
            "<main>%s</main></body></html>" % (_esc(title), CSS, head, inner))


def _flash_box(flash):
    if not flash:
        return ""
    msg, kind = flash[0], (flash[1] if len(flash) > 1 else "ok")
    return '<div class="msg %s">%s</div>' % ("ok" if kind == "ok" else "bad", _esc(msg))


# ------------------------------------------------------------------ 首启 / 登录 / 恢复

def render_setup_page(err="", flash=None):
    inner = (
        '<div class="card"><h2>第一次使用：设置管理员账号</h2>'
        '<p class="hint">这台构建站之前没有登录。先定一个登录名（默认 admin，可以改），'
        '再设密码。这里只有一个管理员账号，用户名只是叫法，不影响权限。'
        '密码只存哈希，任何地方都不会再显示明文。</p>'
        + ('<div class="msg bad">%s</div>' % _esc(err) if err else "")
        + '<form method="post" action="/setup"><div class="grid">'
        '<div class="fld"><label>登录用户名</label>'
        '<input name="user" value="admin" autocomplete="username" required></div>'
        '<div class="fld"><label>管理员密码（至少 8 位）</label>'
        '<input type="password" name="pw" autocomplete="new-password" required></div>'
        '<div class="fld"><label>再输一次</label>'
        '<input type="password" name="pw2" autocomplete="new-password" required></div>'
        '</div><p style="margin-top:16px"><button type="submit">设置并登录</button></p></form>'
        '<p class="hint" style="margin-top:12px">忘了密码怎么办：重启容器后 5 分钟内，'
        '到 <code>/recover</code> 用日志里的一次性恢复码重设。恢复码不写进任何数据文件。</p>'
        '</div>')
    return page("", "设置管理员密码", inner, bare=True)


def render_login_page(err="", flash=None, cur="admin"):
    inner = (
        '<div class="card" style="max-width:420px;margin:60px auto 0">'
        '<h2>登录</h2>'
        + _flash_box(flash)
        + ('<div class="msg bad">%s</div>' % _esc(err) if err else "")
        + '<form method="post" action="/login">'
        '<div class="fld"><label>用户名</label>'
        '<input name="user" value="%s" autocomplete="username" required></div>' % _esc(cur)
        + '<div class="fld" style="margin-top:10px"><label>密码</label>'
        '<input type="password" name="pw" autocomplete="current-password" autofocus required></div>'
        '<p style="margin-top:14px"><button type="submit">登录</button></p></form>'
        '<p class="hint" style="margin-top:14px">忘了密码：先打开 <a href="/recover">/recover</a> 页面，'
        '再 <code>docker restart meson8b-builder</code>，回来贴日志里的新码（5 分钟内有效）。</p>'
        '</div>')
    return page("", "登录", inner, bare=True)


def render_recover_page(state_msg="", usable=False, flash=None):
    cls = "ok" if usable else "warn"
    inner = (
        '<div class="card" style="max-width:520px;margin:60px auto 0">'
        '<h2>用一次性恢复码重设密码</h2>'
        '<div class="msg %s">%s</div>' % (cls, _esc(state_msg)) +
        '<p class="hint">恢复码在容器启动时打印到日志里，只在这一页有效，用过即废。<br>'
        '查看：<code>docker logs meson8b-builder 2>&1 | grep -A3 恢复码</code></p>'
        + _flash_box(flash) +
        '<form method="post" action="/recover">'
        '<div class="fld"><label>恢复码（形如 ABCD-EFGH-JKMN-PQRS）</label>'
        '<input name="code" autocomplete="off" placeholder="XXXX-XXXX-XXXX-XXXX"></div>'
        '<div class="grid" style="margin-top:12px">'
        '<div class="fld"><label>新密码（至少 8 位）</label>'
        '<input type="password" name="pw" autocomplete="new-password"></div>'
        '<div class="fld"><label>再输一次</label>'
        '<input type="password" name="pw2" autocomplete="new-password"></div>'
        '</div><p style="margin-top:14px"><button type="submit">重设密码</button></p></form>'
        '<p class="hint">重设成功会踢掉所有已登录的会话。</p></div>')
    return page("", "恢复管理员密码", inner, bare=True)


# ------------------------------------------------------------------ 改密码

def render_username_page(nav, cur="admin", flash=None):
    inner = (
        '<div class="card"><h2>修改登录用户名</h2>'
        '<p class="hint">当前用户名：<b>%s</b>。改完立刻生效，下次登录用新名字；'
        '密码不变，已登录的设备不受影响。</p>' % _esc(cur)
        + _flash_box(flash)
        + '<form method="post" action="/admin/username"><div class="grid">'
        '<div class="fld"><label>新用户名（2–32 位，字母数字 . _ -）</label>'
        '<input name="user" value="%s" autocomplete="off" required></div>' % _esc(cur)
        + '<div class="fld"><label>当前密码（确认是本人）</label>'
        '<input type="password" name="pw" autocomplete="current-password" required></div>'
        '</div><p style="margin-top:16px"><button type="submit">保存</button></p></form></div>')
    return page(nav, "修改用户名", inner)


def render_password_page(nav, flash=None):
    inner = (
        '<div class="card"><h2>修改管理员密码</h2>'
        '<p class="hint">改完会作废其他设备上的登录，当前这一条保留。</p>'
        + _flash_box(flash) +
        '<form method="post" action="/admin/password"><div class="grid">'
        '<div class="fld"><label>当前密码</label><input type="password" name="old" required></div>'
        '<div class="fld"><label>新密码（至少 8 位）</label><input type="password" name="new" required></div>'
        '<div class="fld"><label>再输一次</label><input type="password" name="new2" required></div>'
        '</div><p style="margin-top:16px"><button type="submit">保存</button></p></form></div>')
    return page(nav, "修改密码", inner)


# ------------------------------------------------------------------ 密钥管理

def _days_left(exp):
    return int((exp - time.time()) // 86400)


def _key_row(k):
    st = "active"
    if k.get("revoked_at"):
        st = "revoked"
    elif (k.get("expires_at") or 0) <= time.time():
        st = "expired"
    if st == "active":
        d = _days_left(k["expires_at"])
        st_html = ('<span class="st warn">还有 %d 天</span>' % d) if d <= 7 else \
                  ('<span class="st ok">有效</span>')
        exp_txt = time.strftime("%Y-%m-%d", time.localtime(k["expires_at"]))
    elif st == "expired":
        st_html = '<span class="st bad">已过期</span>'
        exp_txt = time.strftime("%Y-%m-%d", time.localtime(k["expires_at"]))
    else:
        st_html = '<span class="st bad">已作废</span>'
        exp_txt = time.strftime("%Y-%m-%d", time.localtime(k["expires_at"]))
    last = time.strftime("%m-%d %H:%M", time.localtime(k["last_used_at"])) if k.get("last_used_at") else "—"
    acts = []
    if st != "revoked":
        acts.append('<form method="post" action="/admin/keys" style="display:inline">'
                    '<input type="hidden" name="action" value="extend">'
                    '<input type="hidden" name="id" value="%s">'
                    '<button class="btn2 mini" type="submit">延期 90 天</button></form>' % _esc(k["id"]))
        acts.append('<form method="post" action="/admin/keys" style="display:inline">'
                    '<input type="hidden" name="action" value="revoke">'
                    '<input type="hidden" name="id" value="%s">'
                    '<button class="btn2 mini" type="submit">作废</button></form>' % _esc(k["id"]))
    else:
        acts.append('<form method="post" action="/admin/keys" style="display:inline" '
                    'onsubmit="return confirm(\'删除后不可恢复，确定？\')">'
                    '<input type="hidden" name="action" value="delete">'
                    '<input type="hidden" name="id" value="%s">'
                    '<button class="btn2 mini" type="submit">删除</button></form>' % _esc(k["id"]))
    return ('<tr><td>%s<br><span class="mono" style="color:#6b7280">%s…</span></td>'
            '<td class="mono">%s</td><td>%s</td><td>%s<br><span class="mono">%s</span></td>'
            '<td>%s</td><td class="mono">%s</td><td style="white-space:nowrap">%s</td></tr>'
            % (_esc(k.get("name")), _esc(k.get("prefix")), _esc(", ".join(k.get("scopes") or [])),
               exp_txt, st_html, _esc(k["id"]), last,
               _esc(k.get("builds_total") or 0), " ".join(acts)))


def render_keys_page(nav, flash=None, extra_html="", keys=None, jobs=None, audit=None):
    if KEYS_PROVIDER:
        ctx = KEYS_PROVIDER() or {}
        keys = keys if keys is not None else ctx.get("keys")
        jobs = jobs if jobs is not None else ctx.get("jobs")
        audit = audit if audit is not None else ctx.get("audit")
    keys = keys or []
    jobs = jobs or []
    audit = audit or []
    rows = "".join(_key_row(k) for k in keys) or \
        '<tr><td colspan="7" style="color:#6b7280">还没有 Key。上面签一个。</td></tr>'
    jrows = []
    for j in jobs[:8]:
        st = j.get("status")
        badge = {"done": "ok", "failed": "bad", "running": "warn", "queued": "warn"}.get(st, "")
        size = ""
        for f in (j.get("files") or []):
            if f.get("name", "").endswith(".img.gz"):
                size = "%.1f MB" % (f["size"] / 1048576)
                break
        if j.get("reclaimed"):
            size = "已回收"
        pin = ('<form method="post" action="/admin/job" style="display:inline">'
               '<input type="hidden" name="id" value="%s">'
               '<input type="hidden" name="action" value="%s">'
               '<button class="btn2 mini">%s</button></form>'
               % (_esc(j.get("id")), "unpin" if j.get("pinned") else "pin",
                  "取消保留" if j.get("pinned") else "保留"))
        jrows.append('<tr><td class="mono">%s</td><td>%s</td><td><span class="st %s">%s</span></td>'
                     '<td>%s</td><td>%s</td><td>%s</td></tr>'
                     % (_esc(j.get("id")), _esc(j.get("created")), badge, _esc(st), size,
                        _esc(j.get("origin") or "页面"), pin))
    jrows = "".join(jrows) or '<tr><td colspan="6" style="color:#6b7280">还没有构建记录。</td></tr>'
    arows = "".join('<tr><td class="mono">%s</td><td>%s</td><td class="mono">%s</td><td>%s</td>'
                    '<td>%s</td></tr>' % (_esc(a.get("ts")), _esc(a.get("actor_type")),
                                          _esc(a.get("actor_id")), _esc(a.get("action")),
                                          _esc(a.get("code")))
                    for a in reversed(audit)) or \
        '<tr><td colspan="5" style="color:#6b7280">还没有记录。</td></tr>'
    inner = (
        _flash_box(flash) + extra_html +
        '<div class="card"><h2>签发新 Key</h2>'
        '<p class="hint">给外部系统用。明文只在签完那一刻显示一次，之后只能看到前缀；'
        '有效期不需要了可以延期，但没有「永不过期」。</p>'
        '<form method="post" action="/admin/keys">'
        '<input type="hidden" name="action" value="create"><div class="grid">'
        '<div class="fld"><label>名称（给谁用）</label><input name="name" placeholder="例如 部署脚本" required></div>'
        '<div class="fld"><label>有效期</label><select name="days">'
        '<option value="30">30 天</option><option value="90" selected>90 天</option>'
        '<option value="180">180 天</option></select></div>'
        '<div class="fld"><label>每小时最多构建</label>'
        '<input name="per_hour" type="number" min="1" max="50" value="4"></div></div>'
        '<p class="hint" style="margin:12px 0 6px">范围</p>'
        '<label style="margin-right:16px"><input type="checkbox" name="scope_read" checked> 读状态与列表</label>'
        '<label style="margin-right:16px"><input type="checkbox" name="scope_build" checked> 提交构建</label>'
        '<label style="margin-right:16px"><input type="checkbox" name="scope_download" checked> 下载产物</label>'
        '<label><input type="checkbox" name="scope_diag"> 诊断</label>'
        '<p style="margin-top:16px"><button type="submit">签发</button></p></form></div>'
        '<div class="card"><h2>已签发的 Key <span class="st">%d</span></h2>'
        '<table><thead><tr><th>名称 / 前缀</th><th>范围</th><th>到期</th><th>状态</th>'
        '<th>最后使用</th><th>构建数</th><th>操作</th></tr></thead><tbody>%s</tbody></table></div>'
        '<div class="card"><h2>最近构建与保留</h2>'
        '<p class="hint">默认只保留最近 3 个成功包，更早的包体会被回收（日志和清单留着）。'
        '打了「保留」的不参与回收；外部 Key 提交的构建自动保留 7 天。</p>'
        '<table><thead><tr><th>编号</th><th>创建</th><th>状态</th><th>大小</th><th>来源</th>'
        '<th>保留</th></tr></thead><tbody>%s</tbody></table></div>'
        '<div class="card"><h2>最近审计</h2><table><thead><tr><th>时间</th><th>身份</th>'
        '<th>ID</th><th>动作</th><th>结果</th></tr></thead><tbody>%s</tbody></table>'
        '<p class="hint" style="margin-top:10px">只记凭据的标识，不记 Key 本体，不记密码。</p></div>'
        % (len(keys), rows, jrows, arows))
    return page(nav, "密钥管理", inner)


# ------------------------------------------------------------------ 接口文档

def render_api_doc(nav):
    inner = (
        '<div class="card"><h2>对外接口（v1）</h2>'
        '<p class="hint">鉴权：<code>Authorization: Bearer mbk_…</code>。所有响应同一个信封：'
        '成功 <code>{"ok":true,"data":…}</code>，失败 <code>{"ok":false,"error":{"code":…,"message":…}}</code>。</p>'
        '<table><thead><tr><th>方法</th><th>路径</th><th>作用</th><th>需要范围</th></tr></thead><tbody>'
        '<tr><td>GET</td><td class="mono">/v1/health</td><td>版本、磁盘、队列（不需 Key）</td><td>—</td></tr>'
        '<tr><td>GET</td><td class="mono">/v1/meta</td><td>可勾选的项目、底座包、定制字段默认值</td><td>read</td></tr>'
        '<tr><td>POST</td><td class="mono">/v1/builds</td><td>提交构建，带 ref 幂等</td><td>build</td></tr>'
        '<tr><td>GET</td><td class="mono">/v1/builds/{id}</td><td>查一个构建</td><td>read</td></tr>'
        '<tr><td>GET</td><td class="mono">/v1/builds?limit&amp;offset</td><td>列表（只列本 Key 提交的）</td><td>read</td></tr>'
        '<tr><td>GET</td><td class="mono">/v1/builds/{id}/files/{name}</td><td>下载产物，支持 Range</td><td>download</td></tr>'
        '<tr><td>GET</td><td class="mono">/v1/diag</td><td>诊断：为什么不能构建</td><td>diag</td></tr>'
        '</tbody></table>'
        '<p class="hint" style="margin-top:12px">状态顶层只有四个词：<code>queued</code> / '
        '<code>running</code> / <code>done</code> / <code>failed</code>，中文阶段放在 <code>detail</code>。</p></div>'
        '<div class="card"><h2>提交构建</h2><div class="base">curl -X POST http://192.168.31.33:8099/v1/builds \\\n'
        '  -H "Authorization: Bearer mbk_…" -H "Content-Type: application/json" \\\n'
        '  -d \'{"ref":"deploy-2026-12-13","items":["docker","samba"],\n'
        '       "custom":{"brand":"OpenWrt","lan_ip":"192.168.23.1",\n'
        '                 "root_password":"admin","wifi_ssid":"","wifi_key":"12345678"}}\'</div>'
        '<p class="hint" style="margin-top:10px">同 ref 重复提交返回第一次那个构建，不会重复编译。'
        '队列空闲时一次约 2–4 分钟。</p></div>'
        '<div class="card"><h2>错误码</h2><table><thead><tr><th>HTTP</th><th>code</th><th>含义</th>'
        '<th>怎么办</th></tr></thead><tbody>'
        '<tr><td>400</td><td class="mono">bad_request</td><td>参数不对</td><td>改请求，别重试</td></tr>'
        '<tr><td>401</td><td class="mono">invalid_key / expired_key</td><td>没带、无效、已作废、已过期</td><td>找管理员签新的或延期</td></tr>'
        '<tr><td>403</td><td class="mono">missing_scope</td><td>这个 Key 没有该项权限</td><td>让管理员加范围</td></tr>'
        '<tr><td>404</td><td class="mono">not_found</td><td>构建或文件不存在（可能已被回收）</td><td>别重试</td></tr>'
        '<tr><td>409</td><td class="mono">conflict</td><td>还没构建完就来下载</td><td>等 done</td></tr>'
        '<tr><td>429</td><td class="mono">rate_limited</td><td>超过每小时构建上限</td><td>按 Retry-After 退避</td></tr>'
        '<tr><td>503</td><td class="mono">disk_low</td><td>磁盘剩余不足 4G</td><td>等运维清理</td></tr>'
        '</tbody></table></div>')
    return page(nav, "接口文档", inner)
