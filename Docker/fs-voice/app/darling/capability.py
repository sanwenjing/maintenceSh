"""模型准入检查：能不能真的调工具，不靠它自己说，靠一次实打实的请求。

为什么要做：模型说"我支持 function calling"和它真能返回合法 tool_calls，
是两件事。9B 这一档常见的毛病是返回空 calls、或者名字对参数错。
不合格的模型不允许上岗——这是硬门槛，不是建议。
"""
import json


def probe(ask_tools, tools, log=None):
    """发一个必须调工具才能答的问题，看它给不给得出合法的调用。

    返回 {"ok": bool, "why": str, "name": str, "args": dict, "ms": int}
    """
    log = log or (lambda *a: None)
    sys_p = ("你必须用工具拿到答案，不许自己猜，也不许直接回答。"
             "先说要调哪个工具再调。")
    msgs = [{"role": "user", "content": "现在几点？用工具查，别猜。"}]
    try:
        m = ask_tools(msgs, sys_p) or {}
    except Exception as e:
        return {"ok": False, "why": "调用失败：%s" % str(e)[:80]}
    calls = m.get("tool_calls") or []
    if not calls:
        return {"ok": False,
                "why": "没返回 tool_calls（内容：%s）" % (m.get("content") or "")[:60]}
    tc = calls[0]
    fn = tc.get("function") or {}
    name = fn.get("name") or ""
    known = {t["function"]["name"] for t in tools}
    if name not in known:
        return {"ok": False, "why": "调了个不存在的工具：%s" % name}
    raw = fn.get("arguments")
    try:
        args = raw if isinstance(raw, dict) else json.loads(raw or "{}")
    except Exception:
        return {"ok": False, "why": "参数不是合法 JSON：%s" % str(raw)[:60]}
    if not isinstance(args, dict):
        return {"ok": False, "why": "参数不是对象"}
    if not tc.get("id"):
        # 有些网关不给 id，多轮时接不上；能调但要多轮就危险
        log("准入检查：给了 tool_calls 但没有 id，多轮会接不上")
    return {"ok": True, "why": "", "name": name, "args": args}


def report(ask_tools, tools, log=None):
    r = probe(ask_tools, tools, log)
    if not r["ok"]:
        msg = "模型不合格，不允许上岗：%s" % r["why"]
        if log:
            log("!!", msg)
        return {"ok": False, "detail": msg}
    return {"ok": True, "detail": "能调工具（%s）" % r.get("name")}
