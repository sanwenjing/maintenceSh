"""短信的持久化：SQLite 一张表。

为什么不用 jsonl：短信是聊天记录，要按人翻、要跨重启记得刚才聊到哪、
图片语音这类二进制根本塞不进一行 JSON。一张表全解决。

每个实例（1004 / 1005）各自一个库，互不干扰。
"""
import json
import os
import sqlite3
import time

DDL = """
CREATE TABLE IF NOT EXISTS sms (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  ext       TEXT NOT NULL,        -- 本机分机：1004 / 1005
  direction TEXT NOT NULL,        -- in / out
  peer      TEXT,                 -- 对方号码（1023）
  from_uri  TEXT,                 -- 原始 From/To URI，排查时看
  ctype     TEXT,                 -- text/plain / image/jpeg ...
  body      TEXT,                 -- 文本正文；二进制留空
  media     BLOB,                 -- 二进制原样收下的部分（通道修好后就是整张图）
  bytes     INTEGER,              -- 原始 body 长度，和 media 长度对不上就说明被截断了
  status    TEXT,                 -- 出站投递状态码 202/407/...
  at        TEXT NOT NULL,        -- 可读时间
  ts        REAL NOT NULL         -- 排序、算间隔用
);
CREATE INDEX IF NOT EXISTS idx_sms_peer ON sms (ext, peer, ts DESC);
"""


def connect(path):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    c = sqlite3.connect(path, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA synchronous=NORMAL")
    c.executescript(DDL)
    return c


def add(path, ext, direction, peer="", from_uri="", ctype="", body="",
        media=None, nbytes=0, status=""):
    ts = time.time()
    row = {
        "ext": ext, "direction": direction, "peer": str(peer or ""),
        "from_uri": from_uri or "", "ctype": ctype or "",
        "body": body or "", "media": media,
        "bytes": int(nbytes or (len(body.encode("utf-8")) if body else 0)),
        "status": status or "",
        "at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)),
        "ts": ts,
    }
    try:
        with connect(path) as c:
            cur = c.execute(
                "INSERT INTO sms (ext,direction,peer,from_uri,ctype,body,media,bytes,status,at,ts)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (row["ext"], row["direction"], row["peer"], row["from_uri"], row["ctype"],
                 row["body"], row["media"], row["bytes"], row["status"], row["at"], row["ts"]))
            return cur.lastrowid
    except Exception:
        raise


def get(path, mid):
    """按 id 取一条。转发要用：原件在库里，地址在它身上。"""
    try:
        c = connect(path)
        r = c.execute("select * from sms where id=?", (int(mid),)).fetchone()
        if not r:
            return None
        keys = [d["name"] for d in c.execute("pragma table_info(sms)")]
        return dict(zip(keys, r))
    except Exception:
        return None


def recent(path, ext, peer, limit=8, before_ts=None):
    """最近 N 条，按时间正序返回（直接喂给模型）。"""
    sql = ("SELECT * FROM sms WHERE ext=? AND peer=? "
           + ("AND ts<=? " if before_ts else "")
           + "ORDER BY ts DESC, id DESC LIMIT ?")
    args = [ext, peer] + ([before_ts] if before_ts else []) + [limit]
    try:
        with connect(path) as c:
            rows = c.execute(sql, args).fetchall()
    except Exception:
        return []
    return [dict(r) for r in reversed(rows)]


def thread(path, peer=None, ext=None, limit=50):
    """翻记录用，新的在前。"""
    sql, args = "SELECT id,ext,direction,peer,ctype,body,bytes,status,at FROM sms WHERE 1=1", []
    if ext:
        sql += " AND ext=?"
        args.append(ext)
    if peer:
        sql += " AND peer=?"
        args.append(peer)
    sql += " ORDER BY ts DESC, id DESC LIMIT ?"
    args.append(limit)
    try:
        with connect(path) as c:
            return [dict(r) for r in c.execute(sql, args).fetchall()]
    except Exception:
        return []


def migrate_jsonl(path, jsonl_path, ext=""):
    """把老的 sms.jsonl 搬进库，搬完改名，避免重复导入。"""
    if not os.path.exists(jsonl_path):
        return 0
    n = 0
    try:
        with open(jsonl_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                direction = o.get("direction") or "in"
                peer = o.get("number") or o.get("to") or ""
                at = o.get("at") or time.strftime("%Y-%m-%d %H:%M:%S")
                try:
                    ts = time.mktime(time.strptime(at, "%Y-%m-%d %H:%M:%S"))
                except Exception:
                    ts = time.time()
                with connect(path) as c:
                    c.execute(
                        "INSERT INTO sms (ext,direction,peer,from_uri,ctype,body,bytes,status,at,ts)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?)",
                        (o.get("ext") or ext, direction, str(peer),
                         o.get("from") or "", o.get("content_type") or "",
                         o.get("body") or "", o.get("bytes") or 0,
                         o.get("status") or "", at, ts))
                n += 1
        os.rename(jsonl_path, jsonl_path + ".imported")
    except Exception:
        pass
    return n
