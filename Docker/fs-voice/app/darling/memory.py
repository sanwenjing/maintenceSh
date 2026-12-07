"""记忆：对话流水 + 提炼后的事实。

为什么单独一个库：`sms.db` 管「这条送到没」，`memory.db` 管「这个人是谁、说过
什么、要我怎么做」。混在一起，取上下文就得跨表 union，越写越乱。

电话与短信同表：电话里说过的名字，短信里也得知道。各记各的，等于没有记忆。
"""
import datetime
import hashlib
import os
import re
import sqlite3
import time

CST = datetime.timezone(datetime.timedelta(hours=8))

DDL = """
CREATE TABLE IF NOT EXISTS chat (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  person    TEXT,                 -- person_id，认不准时留空
  peer      TEXT NOT NULL,        -- 原始地址：分机号 / SIP URI / 手机号
  channel   TEXT NOT NULL,        -- call | sms | rcs
  direction TEXT NOT NULL,        -- in | out
  role      TEXT,                 -- user | bot | system
  body      TEXT NOT NULL,        -- 原话，不做摘要
  ticket    TEXT,
  job       TEXT,
  at        TEXT NOT NULL,
  ts        REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_peer_ts   ON chat(peer, ts DESC);
CREATE INDEX IF NOT EXISTS idx_chat_person_ts ON chat(person, ts DESC);

-- 不用部分唯一索引：sqlite 3.7 不认 WHERE 子句，触发器才是通吃的做法
CREATE TABLE IF NOT EXISTS fact (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  person        TEXT NOT NULL,
  kind          TEXT NOT NULL,                    -- fact | preference | rule
  key           TEXT NOT NULL,
  value         TEXT NOT NULL,
  source        TEXT NOT NULL,
  confidence    TEXT NOT NULL DEFAULT 'stated',   -- stated | inferred
  status        TEXT NOT NULL DEFAULT 'active',   -- active | superseded | rejected
  superseded_by INTEGER,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS trg_fact_one_active
BEFORE INSERT ON fact
WHEN NEW.status = 'active'
BEGIN
  SELECT RAISE(ABORT, 'fact: duplicate active key')
  WHERE EXISTS (SELECT 1 FROM fact
                WHERE person = NEW.person AND kind = NEW.kind
                  AND key = NEW.key AND status = 'active');
END;
"""


def connect(path):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    c = sqlite3.connect(path, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    c.executescript(DDL)
    return c


def now_str():
    return datetime.datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")


# ---------------- 对话流水 ----------------

def log_chat(path, peer, channel, direction, body, person="", role="",
             ticket="", job=""):
    body = (body or "").strip()
    if not body:
        return 0
    ts = time.time()
    at = datetime.datetime.fromtimestamp(ts, CST).strftime("%Y-%m-%d %H:%M:%S")
    role = role or ("user" if direction == "in" else "bot")
    try:
        with connect(path) as c:
            cur = c.execute(
                "INSERT INTO chat (person,peer,channel,direction,role,body,ticket,job,at,ts)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (person or "", str(peer or ""), channel, direction, role,
                 body[:4000], ticket or "", job or "", at, ts))
            return cur.lastrowid
    except Exception:
        return 0


def recent(path, peer=None, person=None, limit=8):
    """最近 N 轮，按时间正序返回，直接喂模型。"""
    sql = "SELECT direction,role,body,channel,at FROM chat WHERE 1=1"
    args = []
    if peer:
        sql += " AND peer=?"
        args.append(str(peer))
    if person:
        sql += " AND person=?"
        args.append(person)
    sql += " ORDER BY ts DESC, id DESC LIMIT ?"
    args.append(int(limit))
    try:
        with connect(path) as c:
            rows = c.execute(sql, args).fetchall()
    except Exception:
        return []
    return [dict(r) for r in reversed(rows)]


def search(path, person, kw, limit=10):
    """按关键词翻这个人以前说过的话，带时间。偏好对不上时用它摆证据。"""
    sql = ("SELECT body, at, channel, direction FROM chat "
           "WHERE person=? AND body LIKE ? ORDER BY ts DESC LIMIT ?")
    try:
        with connect(path) as c:
            rows = c.execute(sql, (person, "%" + str(kw) + "%", int(limit))).fetchall()
    except Exception:
        return []
    return [dict(r) for r in rows]


# ---------------- 事实 ----------------

def set_fact(path, person, kind, key, value, source, confidence="stated"):
    """同一个 person+kind+key 只留一条 active；旧值标 superseded 并留痕。
    返回 True 表示真的写进去了（新值），False 表示重复或没写。"""
    if not person or not key or not value:
        return False
    value = str(value).strip()[:500]
    now = now_str()
    try:
        with connect(path) as c:
            old = c.execute(
                "SELECT id, value FROM fact WHERE person=? AND kind=? AND key=? AND status='active'",
                (person, kind, key)).fetchone()
            if old and (old["value"] or "").strip() == value:
                c.execute("UPDATE fact SET updated_at=? WHERE id=?", (now, old["id"]))
                return False
            old_id = old["id"] if old else None
            if old_id:
                c.execute("UPDATE fact SET status='superseded', updated_at=? WHERE id=?",
                          (now, old_id))
            cur = c.execute(
                "INSERT INTO fact (person,kind,key,value,source,confidence,status,created_at,updated_at)"
                " VALUES (?,?,?,?,?,?,'active',?,?)",
                (person, kind, key, value, source, confidence, now, now))
            if old_id:
                c.execute("UPDATE fact SET superseded_by=? WHERE id=?",
                          (cur.lastrowid, old_id))
            return True
    except Exception:
        return False


def set_confidence(path, person, kind, key, level):
    """把一条的置信度改了。level: stated | inferred | low。"""
    try:
        with connect(path) as c:
            cur = c.execute(
                "UPDATE fact SET confidence=?, updated_at=?"
                " WHERE person=? AND kind=? AND key=? AND status='active'",
                (level, now_str(), person, kind, key))
            return cur.rowcount > 0
    except Exception:
        return False


def discard(path, person, kind, key, why=""):
    """标成废弃。不删行：它自己或人随时能翻回来看为什么丢的。"""
    try:
        with connect(path) as c:
            cur = c.execute(
                "UPDATE fact SET status='discarded', updated_at=?"
                " WHERE person=? AND kind=? AND key=? AND status='active'",
                (now_str(), person, kind, key))
            return cur.rowcount > 0
    except Exception:
        return False


def facts(path, person, kind=None):
    sql = "SELECT kind,key,value,source,confidence,updated_at FROM fact WHERE person=? AND status='active'"
    args = [person]
    if kind:
        sql += " AND kind=?"
        args.append(kind)
    sql += " ORDER BY CASE kind WHEN 'rule' THEN 0 WHEN 'preference' THEN 1 ELSE 2 END, updated_at DESC"
    try:
        with connect(path) as c:
            return [dict(r) for r in c.execute(sql, args).fetchall()]
    except Exception:
        return []


def prompt_block(path, person, limit=600):
    """开口前拼给人看的一小段。规则在前，事实在后，压到 600 字以内。"""
    rows = facts(path, person)
    if not rows:
        return ""
    buckets = {"rule": [], "preference": [], "fact": []}
    for r in rows:
        buckets.setdefault(r["kind"], []).append(r["value"])
    lines = []
    if buckets.get("rule"):
        lines.append("规则：" + "；".join(buckets["rule"]))
    if buckets.get("fact"):
        low = {r["value"] for r in rows
               if r["kind"] == "fact" and r.get("confidence") == "low"}
        lines.append("事实：" + "；".join(
            v + ("（这句没听准，别当准的用）" if v in low else "")
            for v in buckets["fact"]))
    if buckets.get("preference"):
        dated = []
        for r in rows:
            if r["kind"] != "preference":
                continue
            d = (r.get("updated_at") or "")[5:10]
            dated.append("%s%s" % (r["value"], ("（%s）" % d) if d else ""))
        if dated:
            lines.append("偏好：" + "；".join(dated))
    return "\n".join(lines)[:limit]


# ---------------- 从一句话里认事实 ----------------

_NAME_RE = re.compile(
    r"我(?:叫|的名字叫)\s*([\u4e00-\u9fa5]{2,4}|[A-Za-z][A-Za-z .]{0,15})(?=[，,。！!？?\s]|$)")
_PREF_RE = re.compile(
    r"我(?:最近|现在|今天|这几天|这阵子|其实|也|不|挺|很|特别|有点)*"
    r"(?:喜欢|爱|讨厌|受不了|习惯|忌口|不吃|不喝|怕|最烦)"
    r"([^。！？!?\n]{1,30})")
_RULE_RE = re.compile(
    r"(以后|从今以后|今后|每次|记住|记着|别再|不要再|必须|一定要|不要再用|不许再)"
    r"([^。！？!?\n]{2,60})")
_NOT_NAME = {"说", "想", "觉得", "看", "听", "问", "们", "的", "不是", "不知道",
             "什么", "啥", "谁", "哪", "多少"}


def _rule_key(text):
    return "rule_" + hashlib.md5(text.encode("utf-8")).hexdigest()[:8]


def learn_from_text(path, person, text, source=""):
    """从一句话里抽出值得记的东西，返回 [(kind, key, value)]。
    只认两类：自我介绍、明确的行为要求。别的靠人确认，不瞎猜。"""
    out = []
    t = (text or "").strip()
    if not t or not person:
        return out

    m = _NAME_RE.search(t)
    if m:
        name = m.group(1).strip(" ，,。.!！")
        if name and name not in _NOT_NAME and not name.startswith(("什么", "啥", "谁")) \
                and len(name) <= 8:
            if set_fact(path, person, "fact", "name", name, source or "chat"):
                out.append(("fact", "name", name))

    for m in _PREF_RE.finditer(t):
        phrase = m.group(0).strip(" ，,。！!？?")
        if len(phrase) < 3:
            continue
        # 原话存着，别提炼成"喜欢/不喜欢"这种二元——他哪天改口，得能看出先后
        if set_fact(path, person, "preference", _rule_key("p:" + phrase), phrase,
                    source or "chat", confidence="inferred"):
            out.append(("preference", _rule_key("p:" + phrase), phrase))

    for m in _RULE_RE.finditer(t):
        rule = (m.group(1) + m.group(2)).strip(" ，,。.!！")
        if len(rule) < 4:
            continue
        if set_fact(path, person, "rule", _rule_key(rule), rule, source or "chat"):
            out.append(("rule", _rule_key(rule), rule))

    return out
