"""回执：一通电话结束必须产出结构化结果，寄回委托人，而不是只在窗口里飘一句。"""
from . import store


def build(ticket, result, quote="", to=None, next_action=""):
    answered, unanswered = [], []
    for i in (ticket or {}).get("items", []):
        if i.get("state") == "done" and i.get("answer"):
            answered.append({"q": i.get("q"), "a": i.get("answer")})
        elif i.get("state") in ("pending", "unknown"):
            unanswered.append(i.get("q"))
    return {
        "ticket_id": (ticket or {}).get("id"),
        "at": store.now_iso(),
        "result": result,
        "answered": answered,
        "unanswered": [q for q in unanswered if q],
        "quote": quote,
        "next_action": next_action,
        "to": (to or (ticket or {}).get("requester") or {}).get("id") if isinstance(to, dict) else (to or (ticket or {}).get("requester") or {}).get("id"),
        "delivered": False,
    }


def save(receipt):
    store.append_jsonl("receipts.jsonl", receipt)
    return receipt


def readable(receipt):
    """给聊天窗口看的一行人话。"""
    bits = []
    if receipt.get("answered"):
        bits.append("已确认：" + "，".join("%s %s" % (x["q"], x["a"]) for x in receipt["answered"]))
    if receipt.get("unanswered"):
        bits.append("没问到：" + "、".join(receipt["unanswered"]))
    if receipt.get("quote"):
        bits.append("对方原话：" + receipt["quote"])
    if receipt.get("next_action"):
        bits.append("下一步：" + receipt["next_action"])
    return "；".join(bits) or "无有效内容"
