"""原生工具调用：让模型先说"要干什么"，代码去办，办完再让它开口。

和 agentloop 的 JSON 动作协议不是一回事：
- JSON 协议是"模型写一行指令，代码解析"，模型容易把字段拼歪；
- 工具调用是协议层的，模型只产出 name + arguments，拼不出花来。
两条并存，用 VOICE_TOOL_MODE 切，出问题能立刻退回老路。
"""
import json
import re

# 这些是"它又开始写协议"的痕迹，绝不能进喇叭。
# 2026-12-09 真机：工具预算用尽后改用不带工具的请求收尾，
# 模型吐了一个字面量 "<tool_call>"，小丽把它念给了小明听。
BAD_SPEECH = re.compile(r"<tool_call|</?tool|```|\"act\"\s*:|\"name\"\s*:")


def _call_args(tc):
    fn = (tc or {}).get("function") or {}
    raw = fn.get("arguments")
    if isinstance(raw, dict):
        return fn.get("name"), raw
    try:
        return fn.get("name"), json.loads(raw or "{}")
    except Exception:
        return fn.get("name"), {}


STOP = "【系统】工具次数到顶了，不要再调工具，直接用已经拿到的结果说一句话。"


def _salvage(out):
    """从一行动作 JSON 里把要说的那句捞出来。捞不到返回空。"""
    t = str(out or "").strip()
    if "{" not in t or "}" not in t:
        return ""
    try:
        j = json.loads(t[t.find("{"): t.rfind("}") + 1])
    except Exception:
        return ""
    if not isinstance(j, dict):
        return ""
    act = str(j.get("act") or j.get("action") or "").strip()
    said = str(j.get("text") or j.get("say") or "").strip()
    if act in ("hangup", "bye", "end"):
        return ""
    return said if act in ("", "say") else ""


def run(ask_tools, messages, system, tools, execute, max_rounds=2, log=None,
        finish=None):
    """跑一轮思考。返回 (最终一句话, 这一轮办了什么的清单)。

    ask_tools(msgs, system) -> {"role":"assistant","content":...,"tool_calls":[...]}
    execute(name, args) -> str
    """
    log = log or (lambda *a: None)
    msgs = list(messages or [])
    notes = []
    data = None
    for i in range(max_rounds + 1):
        data = ask_tools(msgs, system) or {}
        calls = data.get("tool_calls") or []
        content = (data.get("content") or "").strip()
        if not calls:
            return content or None, notes

        # 预算到顶：这一轮的调用照样执行（不然模型手里什么都没有），
        # 然后换成不带工具的请求，逼它用已有结果说人话。
        # 2026-12-09 真机踩到：模型分两轮调 what_time / tasks_list，
        # 第二轮被直接丢掉没执行，第一次通话就回了一句"这句我没听清"。
        if i >= max_rounds:
            msgs.append({"role": "assistant", "content": content or None,
                         "tool_calls": calls})
            for tc in calls:
                name, args = _call_args(tc)
                out = execute(name, args)
                notes.append("%s(%s)" % (name, json.dumps(args, ensure_ascii=False)[:60]))
                msgs.append({"role": "tool", "tool_call_id": tc.get("id") or "",
                             "name": name, "content": str(out)})
            log("工具调用到顶了，最后这轮改成不带工具")
            msgs.append({"role": "user", "content": STOP})
            if finish:
                out = finish(msgs, system)
                if out and BAD_SPEECH.search(out):
                    # 一次不行就再要一次，明说"只要一句口语"
                    msgs.append({"role": "user", "content":
                                 "只用一句口语回答，不要写任何标记、标签、JSON。"})
                    out = finish(msgs, system)
                if out and BAD_SPEECH.search(out):
                    said = _salvage(out)
                    if said:
                        log("收尾吐了动作 JSON，捞出来念：%s" % said[:24])
                        return said, notes
                    log("收尾还是吐了标记，这句不念：%s" % out[:40])
                    return None, notes
                return (out or None), notes
            return (ask_tools(msgs, system) or {}).get("content") or None, notes

        msgs.append({"role": "assistant", "content": content or None,
                     "tool_calls": calls})
        for tc in calls:
            name, args = _call_args(tc)
            out = execute(name, args)
            notes.append("%s(%s)" % (name, json.dumps(args, ensure_ascii=False)[:60]))
            msgs.append({"role": "tool", "tool_call_id": tc.get("id") or "",
                         "name": name, "content": str(out)})
    return (data or {}).get("content") or None, notes
