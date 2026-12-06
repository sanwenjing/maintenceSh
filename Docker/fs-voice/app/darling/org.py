"""组织与代理：层级、额度、审批、超时默认动作。

规则来源：SKILL.md「组织与代理」一节。
一句话：层级定找谁，后果定要不要找，期限定多早找，默认值定等不到怎么办。
"""
import time

from . import identity, store

APPROVALS = "org/approvals.jsonl"
JOURNAL = "org/journal.jsonl"
RED_LINES = ("伪造", "冒充", "骗", "套取", "泄露他人资料")


def person_org(pid):
    p = identity.get_person(pid) or {}
    return {
        "reports_to": p.get("reports_to") or "",
        "backup": p.get("backup_superior") or "",
        "authority": p.get("authority") or {},
    }


def chain(pid, limit=3):
    """往上追汇报线，最多 limit 跳，防环。"""
    out, cur, seen = [], pid, {pid}
    for _ in range(limit):
        sup = person_org(cur)["reports_to"]
        if not sup or sup in seen:
            break
        out.append(sup)
        seen.add(sup)
        cur = sup
    return out


def superior_of(pid):
    c = chain(pid, 1)
    return c[0] if c else ""


def _authority(pid):
    a = person_org(pid)["authority"] or {}
    return {
        "max_amount": float(a.get("max_amount", 0) or 0),
        "can_commit": bool(a.get("can_commit", False)),
        "external_commit": bool(a.get("external_commit", False)),
    }


def classify(action):
    """四档判定：auto / notify / ask / hold。

    action 里认的字段：
      amount      金额（元，0 表示不花钱）
      reversible  能不能撤回（默认 True）
      external    有没有对外承诺（默认 False）
      people      牵扯几个人（默认 1）
      red_line    是否碰红线（默认 False）
      pid         谁在做这件事
    """
    text = str(action.get("text") or "")
    if action.get("red_line") or any(w in text for w in RED_LINES):
        return "hold", "碰红线，不做"
    pid = action.get("pid") or ""
    auth = _authority(pid) if pid else {"max_amount": 0, "can_commit": False, "external_commit": False}
    amount = float(action.get("amount") or 0)
    reversible = action.get("reversible", True)
    external = bool(action.get("external") or False)

    if external and not auth["external_commit"]:
        return "ask", "对外承诺得由上级点头"
    if amount > 0 and amount > auth["max_amount"]:
        return "ask", "超出额度（上限 %g 元）" % auth["max_amount"]
    if not reversible:
        return "ask", "不可撤回，需要上级确认"
    if int(action.get("people") or 1) >= 4:
        return "notify", "牵扯的人多，办完报一声"
    return "auto", "额度内、可撤回、不对外承诺"


def create_approval(pid, ticket_id, action, reason, ttl_min=60, default_action="hold",
                    approver=""):
    rec = {
        "id": "A%03d" % (len(store.read_jsonl(APPROVALS, 0) or []) + 1),
        "person_id": pid,
        "approver": approver or superior_of(pid) or pid,
        "ticket_id": ticket_id,
        "action": action,
        "reason": reason,
        "ttl_min": ttl_min,
        "default_action": default_action,
        "created": store.now_iso(),
        "deadline": time.time() + ttl_min * 60,
        "state": "pending",
    }
    store.append_jsonl(APPROVALS, rec)
    return rec


def pending(pid=None):
    out = []
    for r in store.read_jsonl(APPROVALS, 200):
        if r.get("state") != "pending":
            continue
        if pid and r.get("approver") != pid and r.get("person_id") != pid:
            continue
        out.append(r)
    return out


def approve(aid, by="", code_ok=False):
    return _set_state(aid, "approved", by, code_ok)


def reject(aid, by="", why=""):
    return _set_state(aid, "rejected", by, False, why)


def _set_state(aid, state, by, code_ok, why=""):
    rows = store.read_jsonl(APPROVALS, 500)
    hit = None
    for r in rows:
        if r.get("id") == aid and r.get("state") == "pending":
            r["state"] = state
            r["decided_at"] = store.now_iso()
            r["decided_by"] = by
            r["code_ok"] = bool(code_ok)
            if why:
                r["note"] = why
            hit = r
    if hit:
        _rewrite(rows)
        journal({"kind": "approval_" + state, "approval": aid, "by": by,
                 "ticket": hit.get("ticket_id")})
    return hit


def _rewrite(rows):
    try:
        p = store.path(APPROVALS)
        with open(p, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(store.json.dumps(r, ensure_ascii=False) + "\n")
    except Exception:
        pass


def sweep(now=None):
    """到点没批的：按默认动作处理，并明确回报"没等到您"。"""
    now = now or time.time()
    rows = store.read_jsonl(APPROVALS, 500)
    changed = []
    for r in rows:
        if r.get("state") != "pending":
            continue
        if float(r.get("deadline") or 0) > now:
            continue
        r["state"] = "expired"
        r["decided_at"] = store.now_iso()
        r["applied_default"] = r.get("default_action") or "hold"
        changed.append(r)
    if changed:
        _rewrite(rows)
        for r in changed:
            journal({"kind": "approval_expired", "approval": r["id"],
                     "ticket": r.get("ticket_id"), "default": r.get("applied_default")})
    return changed


def journal(obj):
    obj = dict(obj)
    obj.setdefault("at", store.now_iso())
    store.append_jsonl(JOURNAL, obj)
    return obj
