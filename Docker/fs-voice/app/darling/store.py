"""落盘：原子写、append-only 流水、工单一单一文件。"""
import json
import os
import tempfile
import time
from datetime import datetime, timedelta, timezone

DATA_DIR = os.environ.get("VOICE_DATA_DIR", "/opt/voice/data")
# 容器镜像里没有 tzdata，TZ 设了也不生效（time.tzname 仍是 UTC）。
# 所以本地时间只能自己按 +08:00 算，别再依赖 time.localtime。
LOCAL_TZ = timezone(timedelta(hours=8))


def local_now():
    return datetime.now(LOCAL_TZ)


def ensure(*sub):
    p = os.path.join(DATA_DIR, *sub) if sub else DATA_DIR
    try:
        os.makedirs(p, exist_ok=True)
    except Exception:
        pass
    return p


def path(*parts):
    return os.path.join(DATA_DIR, *parts)


def read_json(name, default=None):
    p = path(name)
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default if default is not None else {}


def write_json(name, obj):
    """先写临时文件再 rename：进程被杀也不会留下半个 json。"""
    p = path(name)
    ensure(os.path.dirname(name)) if os.path.dirname(name) else ensure()
    try:
        d = os.path.dirname(p)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.replace(tmp, p)
        return True
    except Exception:
        return False


def append_jsonl(name, obj):
    p = path(name)
    ensure(os.path.dirname(name)) if os.path.dirname(name) else ensure()
    try:
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")
        return True
    except Exception:
        return False


def read_jsonl(name, limit=None):
    p = path(name)
    out = []
    try:
        with open(p, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except Exception:
                        pass
    except FileNotFoundError:
        pass
    return out[-limit:] if limit else out


def now_str():
    return local_now().strftime("%Y-%m-%d %H:%M:%S")


def now_iso():
    return local_now().strftime("%Y-%m-%dT%H:%M:%S+08:00")
