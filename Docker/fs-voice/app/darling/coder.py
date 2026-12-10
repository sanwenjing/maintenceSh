# -*- coding: utf-8 -*-
"""受限执行器 —— 让机器人能"自己算"，也能跑你给的代码。

跟"塞一堆正则"的区别：规则永远补不全，能执行代码才是通用能力。
但执行不等于放行，这个文件做三件事：

1. **先读懂**（review）：静态扫一遍——导入了什么、碰了哪些路径和地址、
   有没有删盘/改权限这类不可逆动作、大概要跑多久。给出的是一段人能看的话，
   不是"代码看起来没问题"。
2. **再执行**（run）：起一个独立 python 进程跑，进程里装 sys.addaudithook，
   文件、网络、子进程每一次真实动作都要过这个钩子。政策由调用方给：
   默认只许读写自己的工作目录、只许连白名单里的地址；用户明确放开才放开。
3. **留底**（audit）：谁的代码、代码原文、结果、碰过的路径和域名、耗时，
   一行一条写进 `data/_code_log.jsonl`。出事能回放，这是唯一的取证手段。

审计钩子的两个事实依据（不是想当然）：
  * sys.addaudithook 装上后没法卸载，被调代码删不掉；
  * open / socket.connect / subprocess.Popen / os.system 都会触发审计事件，
    在钩子里 raise 就等于当场取消这次操作。
"""
import json
import os
import re
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SANDBOX = os.path.join(HERE, "_sandbox.py")
DATA = os.environ.get("VOICE_DATA_DIR", "/opt/voice/data")
LOG = os.path.join(DATA, "_code_log.jsonl")

# 允许写的位置：自己的数据、临时目录、整个 app 目录
DEFAULT_ROOTS = [DATA, os.path.join(os.path.dirname(DATA), "tmp"),
                 "/opt/voice/tmp", "/opt/voice", "/tmp"]
# 允许连的地址：整个内网 + 自己的域名（* 通配）
# 2026-12-04 用户明确要求全部上网：除了云厂商的元数据地址（169.254.169.254，
# 那是能换机器凭据的口子），别的都放；连了什么照样写进 _code_log.jsonl。
DEFAULT_HOSTS = ["*"]
NEVER_HOSTS = ["169.254.169.254", "metadata.google.internal"]


def host_ok(host, hosts=None):
    """host 是否在白名单里，支持 192.168.* 这种写法。"""
    host = (host or "").strip().lower()
    if not host:
        return False
    if host in NEVER_HOSTS:
        return False
    for h in (hosts if hosts is not None else DEFAULT_HOSTS):
        h = (h or "").strip().lower()
        if not h:
            continue
        if h == "*":                    # 全放开（用户 2026-12-04 明确要求）
            return True
        if h.endswith(".*"):            # 192.168.* 这种当网段前缀
            if host.startswith(h[:-1]):
                return True
        elif h.startswith("*."):        # *.example.com
            if host.endswith(h[1:]) or host == h[2:]:
                return True
        elif host == h or host.endswith("." + h):
            return True
    return False

import behave

TIMEOUT = float(behave.get("code_timeout_sec"))
MAX_OUT = 500

# 会先停下来念一遍的动作：不可逆、影响系统、写满磁盘
DANGER = [
    (r"rm\s+-[a-zA-Z]*r[a-zA-Z]*f?\s+/(\s|$|\*)", "递归删除根目录"),
    (r"mkfs(\.\w+)?\s", "格式化文件系统"),
    (r"\bdd\s+if=", "裸写设备"),
    (r"\b(shutdown|reboot|halt|poweroff)\b", "关机/重启"),
    (r"chmod\s+-R\s+777\s+/", "全盘改权限"),
    (r"\btruncate\s+-s\s*0\b.*/(etc|bin|usr)", "清空系统文件"),
    (r":\(\)\s*\{.*\};?\s*:", "fork 炸弹"),
    (r">\s*/dev/sd[a-z]", "覆盖磁盘设备"),
]

_RISKY_CALLS = {
    "remove": "删文件", "unlink": "删文件", "rmdir": "删目录", "rmtree": "递归删目录",
    "rename": "改名/移动", "system": "执行系统命令", "Popen": "起子进程",
    "run": "起子进程", "call": "起子进程", "chmod": "改权限", "chown": "改属主",
    "write_text": "写文件", "write_bytes": "写文件", "urlopen": "访问网络",
    "connect": "建立连接", "post": "发请求", "get": "发请求",
}

_PATH_RE = re.compile(r"(/[\w./\-]{3,}|[A-Za-z]:\\\\[\w\\\\.\-]{3,})")
_URL_FULL = re.compile(r"https?://[^\s'\"\)]+")
_URL_HOST = re.compile(r"https?://([\w.\-]+)")


def _walk_strings(node):
    import ast
    for n in ast.walk(node):
        if isinstance(n, ast.Constant) and isinstance(n.value, str):
            yield n.value


def _writes(tree):
    """这段代码有没有在写东西（open 带写模式 / .write / os 破坏性函数）。"""
    import ast
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            f = n.func
            name = f.id if isinstance(f, ast.Name) else (f.attr if isinstance(f, ast.Attribute) else "")
            if name in ("remove", "unlink", "rmdir", "mkdir", "makedirs", "rename",
                        "replace", "chmod", "chown", "write", "writelines", "write_text",
                        "write_bytes", "touch", "truncate", "copy", "copyfile", "move"):
                return True
            if name == "open":
                mode = ""
                if len(n.args) > 1 and isinstance(n.args[1], ast.Constant):
                    mode = str(n.args[1].value)
                for kw in n.keywords:
                    if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
                        mode = str(kw.value.value)
                if any(c in mode for c in "wax+"):
                    return True
    return False


def review(code, roots=None, hosts=None, allow_net=True):
    """读懂一段代码。返回 dict：summary/risks/touched_hint/needs_confirm/ok。"""
    import ast
    roots = roots or DEFAULT_ROOTS
    hosts = hosts or DEFAULT_HOSTS
    out = {"ok": False, "summary": [], "risks": [], "needs_confirm": False,
           "imports": [], "paths": [], "urls": []}
    if not (code or "").strip():
        out["risks"].append("代码是空的")
        return out
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        out["risks"].append("语法就不对：第 %s 行 %s" % (e.lineno, e.msg))
        return out
    out["ok"] = True

    imports, calls = [], []
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            imports += [a.name.split(".")[0] for a in n.names]
        elif isinstance(n, ast.ImportFrom) and n.module:
            imports.append(n.module.split(".")[0])
        elif isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
            if n.func.attr in _RISKY_CALLS:
                calls.append((_RISKY_CALLS[n.func.attr], n.func.attr, n.lineno))
    out["imports"] = sorted(set(imports))
    out["calls"] = calls

    for s in _walk_strings(tree):
        for m in _URL_HOST.finditer(s):
            if m.group(1) not in out["urls"]:
                out["urls"].append(m.group(1))
        # 整条 URL 先抹掉再找路径：URL 里那个 /healthz 不是本地路径
        s2 = _URL_FULL.sub(" ", s)
        for m in _PATH_RE.finditer(s2):
            p = m.group(1)
            if p.startswith("//") or p.startswith("/v1"):
                continue
            if p not in out["paths"]:
                out["paths"].append(p)

    # 人话摘要
    if imports:
        out["summary"].append("导入：" + "、".join(sorted(set(imports))))
    if out["paths"]:
        out["summary"].append("涉及路径：" + "、".join(out["paths"][:5]))
    if out["urls"]:
        out["summary"].append("涉及地址：" + "、".join(out["urls"][:5]))
    if calls:
        seen = []
        for desc, _a, ln in calls:
            if desc not in seen:
                seen.append(desc)
        out["summary"].append("会做的事：" + "、".join(seen))
    if not out["summary"]:
        out["summary"].append("纯计算，不碰文件和网络")

    # 风险
    for pat, label in DANGER:
        if re.search(pat, code, re.I):
            out["risks"].append("含有「%s」，不可逆，必须先确认" % label)
            out["needs_confirm"] = True
    if not allow_net:
        bad = [h for h in out["urls"] if not host_ok(h, hosts)]
        if bad:
            out["risks"].append("要访问白名单外的地址：%s，需要你放开" % "、".join(bad))
            out["needs_confirm"] = True
    # 只有"看起来在写"才把工作目录外的路径当风险；读是放开的
    writeish = _writes(tree)
    outside = []
    if writeish:
        for p in out["paths"]:
            if p.startswith("/") and not any(p.startswith(r) for r in roots):
                outside.append(p)
    if outside:
        out["risks"].append("要碰工作目录外的路径：%s" % "、".join(outside[:4]))
        out["needs_confirm"] = True
    if "__import__" in code or "importlib" in code:
        out["risks"].append("动态导入，实际会加载什么看不出来")
        out["needs_confirm"] = True
    return out


def _policy(roots, hosts, allow_net, allow_write_outside, workspace):
    return {
        "roots": roots,
        "hosts": [] if not allow_net else (hosts or []),
        "allow_net": bool(allow_net),
        "allow_write_outside": bool(allow_write_outside),
        "workspace": workspace,
    }


def run(code, who="", roots=None, hosts=None, allow_net=True,
        allow_write_outside=False, confirmed=False, timeout=None):
    """执行。返回 dict：ok/out/err/secs/touched/blocked。"""
    import subprocess

    roots = roots or DEFAULT_ROOTS
    hosts = hosts or DEFAULT_HOSTS
    if not confirmed:
        rv = review(code, roots, hosts, allow_net)
        if rv.get("needs_confirm"):
            return {"ok": False, "blocked": "needs_confirm", "review": rv,
                    "out": "", "err": "", "secs": 0.0, "touched": []}

    tmp = tempfile.mkdtemp(prefix="code-")
    codef = os.path.join(tmp, "user_code.py")
    polf = os.path.join(tmp, "policy.json")
    resf = os.path.join(tmp, "result.json")
    try:
        with open(codef, "w", encoding="utf-8") as f:
            f.write(code)
        with open(polf, "w", encoding="utf-8") as f:
            json.dump(_policy(roots, hosts, allow_net, allow_write_outside, tmp), f)

        t0 = time.time()
        try:
            p = subprocess.run([sys.executable, "-I", SANDBOX, polf, codef, resf],
                               capture_output=True, text=True,
                               timeout=timeout or TIMEOUT)
            rc, err = p.returncode, (p.stderr or "")[-800:]
        except subprocess.TimeoutExpired:
            rc, err = -9, "超过 %d 秒还没算完，已经掐掉" % int(timeout or TIMEOUT)
        secs = time.time() - t0

        res = {}
        try:
            with open(resf, encoding="utf-8") as f:
                res = json.load(f)
        except Exception:
            pass

        out = (res.get("out") or "")[:MAX_OUT]
        if len(res.get("out") or "") > MAX_OUT:
            out += "…（截断）"
        err = (res.get("err") or err or "")[:400]
        blocked = res.get("blocked") or []
        touched = [t for t in (res.get("touched") or [])
                   if not str(t).endswith("result.json")      # 沙箱自己的回执
                   and not re.search(r"^read:/(usr/lib|lib|usr/local/lib)", str(t))]  # 标准库
        if blocked:
            # 钩子拦住的时候，栈里那句 PermissionError 不如这句话有用
            err = "挡下了：" + "；".join(blocked[:3])
        result = {
            "ok": rc == 0 and not res.get("error"),
            "out": out, "err": err, "secs": round(secs, 2),
            "touched": touched, "blocked": "; ".join(blocked[:5]),
        }
        _audit(who, code, result, allow_net, allow_write_outside)
        return result
    finally:
        for p in (codef, polf, resf):
            try:
                os.unlink(p)
            except OSError:
                pass
        try:
            os.rmdir(tmp)
        except OSError:
            pass


def _audit(who, code, result, allow_net, allow_write_outside):
    rec = {
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "who": who, "code": code[:4000],
        "ok": result.get("ok"), "out": (result.get("out") or "")[:300],
        "err": (result.get("err") or "")[:300],
        "secs": result.get("secs"), "touched": result.get("touched", [])[:20],
        "allow_net": allow_net, "allow_write_outside": allow_write_outside,
    }
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def explain(review_dict):
    """把 review 结果说成一句人话，给短信/电话用。"""
    if not review_dict.get("ok"):
        return "这段代码我没读懂：" + "；".join(review_dict.get("risks") or ["格式不对"])
    parts = ["；".join(review_dict.get("summary") or [])]
    risks = review_dict.get("risks") or []
    if risks:
        parts.append("要注意：" + "；".join(risks))
    else:
        parts.append("没看出危险动作")
    return "。".join(parts) + "。"
