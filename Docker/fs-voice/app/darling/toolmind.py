"""原生工具调用：让模型先说"要干什么"，代码去办，办完再让它开口。

和 agentloop 的 JSON 动作协议不是一回事：
- JSON 协议是"模型写一行指令，代码解析"，模型容易把字段拼歪；
- 工具调用是协议层的，模型只产出 name + arguments，拼不出花来。
两条并存，用 VOICE_TOOL_MODE 切，出问题能立刻退回老路。
"""
import json


def _call_args(tc):
    fn = (tc or {}).get("function") or {}
    raw = fn.get("arguments")
    if isinstance(raw, dict):
        return fn.get("name"), raw
    try:
        return fn.get("name"), json.loads(raw or "{}")
    except Exception:
        return fn.get("name"), {}


def run(ask_tools, messages, system, tools, execute, max_rounds=2, log=None):
    """跑一轮思考。返回 (最终一句话, 这一轮办了什么的清单)。

    ask_tools(msgs, system) -> {"role":"assistant","content":...,"tool_calls":[...]}
    execute(name, args) -> str
    """
    log = log or (lambda *a: None)
    msgs = [{"role": "system", "content": system}] + list(messages or [])
    notes = []
    data = None
    for i in range(max_rounds + 1):
        data = ask_tools(msgs, system) or {}
        calls = data.get("tool_calls") or []
        content = (data.get("content") or "").strip()
        if not calls:
            return content or None, notes
        if i >= max_rounds:
            log("工具调用到顶了，收手")
            return content or None, notes
        msgs.append({"role": "assistant", "content": content or None,
                     "tool_calls": calls})
        for tc in calls:
            name, args = _call_args(tc)
            out = execute(name, args)
            notes.append("%s(%s)" % (name, json.dumps(args, ensure_ascii=False)[:60]))
            msgs.append({"role": "tool", "tool_call_id": tc.get("id") or "",
                         "name": name, "content": str(out)})
    return (data or {}).get("content") or None, notes
