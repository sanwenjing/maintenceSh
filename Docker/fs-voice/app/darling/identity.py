"""身份：号码 -> 人 -> 档案。

一个号可以对应多个人（家庭号、前台号），一个人可以有多个号。
认不准就按陌生人走，绝不套用别人的档案。
"""
import re
import time

from . import store

NUMBERS = "numbers.json"
PERSONS = "persons.json"

# 档案里过期即降级的字段（天）
DEFAULT_EXPIRE = {"work_hours": 365, "job": 365, "home_area": 730}


def digits_of(uri):
    """从 sip:1004@host / <sip:13800000000@x> / tel:+86... 里取出号码。"""
    if not uri:
        return ""
    s = str(uri)
    m = re.search(r"sips?:([^@>;]+)", s, re.I)
    if m:
        s = m.group(1)
    s = re.sub(r"[^\d+]", "", s)
    return s.lstrip("+")


def load_numbers():
    return store.read_json(NUMBERS, {})


def save_numbers(d):
    store.write_json(NUMBERS, d)


def load_persons():
    return store.read_json(PERSONS, {})


def save_persons(d):
    store.write_json(PERSONS, d)


def provision(number):
    """陌生号先落档再说话：宁可名字空着，也不让同一个人每次都被问一遍。"""
    pid = new_person_id(number)
    upsert_person(pid, {"kind": "human", "onboarded": False,
                        "source": "call:%s" % number})
    if number:
        bind(number, pid)
    return pid


def bind(number, person_id, kind="mobile", primary=True):
    nums = load_numbers()
    rec = nums.get(number) or {"person_ids": [], "type": kind, "label": "", "status": "verified"}
    if person_id not in rec["person_ids"]:
        rec["person_ids"].append(person_id)
    rec["last_confirmed_at"] = store.now_iso()
    rec["status"] = "verified"
    if primary:
        rec["primary_for"] = person_id
    nums[number] = rec
    save_numbers(nums)
    return rec


def resolve(number):
    """返回 (person_id 或 None, 说明)。共用号返回 (None, 'shared')，交给对话去问是哪位。"""
    if not number:
        return None, "no_number"
    rec = load_numbers().get(number)
    if not rec:
        return None, "unknown"
    ids = [x for x in rec.get("person_ids", []) if x]
    if len(ids) == 1:
        p = load_persons().get(ids[0])
        if p:
            return ids[0], "ok"
    if len(ids) > 1:
        return None, "shared"
    return None, "unknown"


def get_person(pid):
    return load_persons().get(pid) or {}


def upsert_person(pid, fields):
    persons = load_persons()
    p = persons.get(pid) or {"id": pid, "kind": "human", "created_at": store.now_iso()}
    p.update(fields or {})
    p["updated_at"] = store.now_iso()
    persons[pid] = p
    save_persons(persons)
    return p


def new_person_id(number):
    base = "p_" + (number or "unknown")[-6:]
    pid, i = base, 1
    persons = load_persons()
    while pid in persons:
        i += 1
        pid = "%s_%d" % (base, i)
    return pid


# ---------- 档案 ----------

def profile(pid):
    return store.read_json("profiles/%s.json" % pid, {"person_id": pid, "entries": []})


def save_profile(pid, prof):
    store.write_json("profiles/%s.json" % pid, prof)


def add_entry(pid, category, key, value, source="call", confidence="stated", affects=None):
    """一条档案一行。affects 填不出来的就不该存——这个判断写在调用处。"""
    prof = profile(pid)
    entries = prof.setdefault("entries", [])
    entry = {
        "id": "e%03d" % (len(entries) + 1),
        "category": category,
        "key": key,
        "value": value,
        "source": source,
        "confidence": confidence,
        "updated_at": store.now_iso(),
        "expires_hint": "%dd" % DEFAULT_EXPIRE.get(key, 0) if key in DEFAULT_EXPIRE else "",
        "affects": affects or [],
    }
    for i, e in enumerate(entries):
        if e.get("key") == key and e.get("category") == category:
            entry["id"] = e.get("id", entry["id"])
            entries[i] = entry
            save_profile(pid, prof)
            return entry
    entries.append(entry)
    save_profile(pid, prof)
    return entry


def entries(pid, category=None):
    es = profile(pid).get("entries", [])
    return [e for e in es if not category or e.get("category") == category]


def value_of(pid, key, default=None):
    for e in entries(pid):
        if e.get("key") == key:
            return e.get("value")
    return default


def display_name(pid):
    p = get_person(pid)
    return p.get("display_name_at_call") or p.get("name") or ""


def greeting_name(pid):
    """电话里怎么称呼：优先档案里的称呼偏好，其次姓名。"""
    pref = value_of(pid, "call_name")
    return pref or display_name(pid)


def is_onboarded(pid):
    p = get_person(pid)
    return bool(p.get("name")) and bool(p.get("onboarded"))


def create_by_call(number, name, window=None, title=None):
    pid = new_person_id(number)
    upsert_person(pid, {"name": name, "display_name_at_call": name, "onboarded": True,
                        "source": "call:%s" % number})
    bind(number, pid)
    if name:
        add_entry(pid, "fact", "name", name, source="call:%s" % number)
    if window:
        # 这是"方便接听时间"，不是免打扰。两个别混：前者是偏好，后者是禁令。
        add_entry(pid, "fact", "preferred_call_time", window,
                  source="call:%s" % number, affects=["timing"])
    if title:
        add_entry(pid, "fact", "self_title", title, source="call:%s" % number)
    return pid


def touch(pid):
    p = get_person(pid)
    if not p:
        return
    p["last_contact"] = store.now_iso()
    upsert_person(pid, p)


# ---------- 种子 ----------

def seed_from_env():
    """VOICE_OWNER_NUMBER + VOICE_OWNER_NAME 把号码和人对上，省得第一次还要建档。"""
    import os
    num = (os.environ.get("VOICE_OWNER_NUMBER", "") or "").strip()
    name = (os.environ.get("VOICE_OWNER_NAME", "") or "").strip()
    if not num:
        return None
    d = digits_of(num)
    pid, why = resolve(d)
    if pid:
        return pid
    pid = new_person_id(d)
    upsert_person(pid, {"name": name or "老板", "display_name_at_call": name or "老板",
                        "onboarded": True, "source": "env"})
    bind(d, pid)
    return pid
