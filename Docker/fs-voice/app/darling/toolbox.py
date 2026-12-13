"""工具：一张表，电话、短信、接口三条通道共用。

为什么要有这一层：以前每加一个能力，改提示词、改解析、改三条通道各一处。
现在只注册一个工具——名字、参数、说明、执行函数，模型自己决定什么时候调。
判断归模型，执行归这里；代码只负责三件事：卡超时、截返回、留痕。
"""
import concurrent.futures as cf
import json
import time

from . import store

REG = {}
FILE = "toolcalls.jsonl"


def _log(*a):
    try:
        print("[tool]", *a, flush=True)
    except Exception:
        pass


def tool(name, desc, params=None, timeout=8, max_out=1200, write=False, danger=""):
    """注册一个工具。params 是 JSON Schema 的 properties（不带外层 object）。"""
    def deco(fn):
        REG[name] = {
            "name": name,
            "desc": desc,
            "params": {"type": "object", "properties": params or {},
                       "required": [k for k, v in (params or {}).items()
                                    if v.get("required")]},
            "fn": fn,
            "timeout": float(timeout),
            "max_out": int(max_out),
            "write": bool(write),
            "danger": danger,
        }
        return fn
    return deco


def _clean_schema(p):
    """把参数表收拾成 OpenAI 认的样子。

    历史写法把 "required": true 写在每个属性里（例如
    {"text": {"type": "string", "required": true}}），老模型睁一只眼闭一只眼，
    换成校验严格的模型（deepseek-flash 走官方校验）就直接 400：
        Invalid schema: at '/properties/text/required': true is not of type "array"
    这里把属性里的 required 提出来，汇成顶层数组，属性里一律不留。
    """
    if not isinstance(p, dict):
        return {"type": "object", "properties": {}}, []
    props = p.get("properties")
    need = list(p.get("required") or [])
    if isinstance(props, dict):
        clean = {}
        for k, v in props.items():
            v = dict(v) if isinstance(v, dict) else {"type": "string"}
            if v.pop("required", False) is True and k not in need:
                need.append(k)
            clean[k] = v
        props = clean
    else:
        props = {}
    out = {"type": p.get("type") or "object", "properties": props}
    if need:
        out["required"] = need
    for k in ("additionalProperties", "description"):
        if k in p:
            out[k] = p[k]
    return out, need


def specs(names=None):
    out = []
    for n, t in REG.items():
        if names and n not in names:
            continue
        params, _need = _clean_schema(t["params"])
        out.append({"type": "function", "function": {
            "name": n, "description": t["desc"], "parameters": params}})
    return out


def names():
    return sorted(REG)


def _clip(s, n):
    s = str(s if s is not None else "")
    return s if len(s) <= n else s[:n] + "…（后面还有，先说重点）"


def run(name, args, ctx=None):
    """跑一个工具。任何异常都变成一句"没办成"，绝不把栈甩给模型。"""
    t = REG.get(str(name or ""))
    if not t:
        return "没有这个工具：%s" % name
    if not isinstance(args, dict):
        args = {}
    t0 = time.time()
    try:
        with cf.ThreadPoolExecutor(max_workers=1) as ex:
            fut = ex.submit(t["fn"], args, ctx or {})
            out = fut.result(timeout=t["timeout"])
        ok = True
    except cf.TimeoutError:
        out, ok = "这个工具超时了，没办成", False
    except Exception as e:
        out, ok = "没办成：%s" % str(e)[:120], False
    ms = int((time.time() - t0) * 1000)
    text = _clip(out, t["max_out"])
    try:
        with open(store.path(FILE), "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "at": store.now_str(), "name": t["name"], "args": args,
                "ctx": {k: v for k, v in (ctx or {}).items() if k in ("num", "channel", "voice")},
                "ok": ok, "ms": ms, "out": text[:300],
            }, ensure_ascii=False) + "\n")
    except Exception as e:
        _log("留痕失败：", e)
    _log("%s(%s) %sms ok=%s -> %s" % (t["name"], json.dumps(args, ensure_ascii=False)[:80],
                                     ms, ok, text[:60]))
    return text
