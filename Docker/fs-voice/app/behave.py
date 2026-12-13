# -*- coding: utf-8 -*-
"""行为参数：一台机器"该怎么表现"的东西，集中在一个文件里。

分工：
  * 环境变量（compose/.env）只管部署身份和地址——分机号、密码、服务地址。
  * 这里管行为：免打扰时段、通话硬上限、录音保留、去重窗口、记忆条数、
    互打轮次、静默挂断、自学节奏……这些是"这台机器现场该怎么表现"，
    改一次不用动代码，模型也能通过 POST /tune 调。

优先级：环境变量 > data/tune.json > 本文件的 DEFAULT。
保留环境变量优先，是为了老 .env 不改也能跑；同理环境变量没设时，
一律回落到这里，不再靠"VOICE_NAME 是不是小丽"这种猜法。

2026-12-11 起因：`VOICE_AGENT_LOOP` 以前靠名字猜，改个名整个脑子会静默退回老协议；
`SIP_HANGUP_SILENCE` 代码默认 20、.env 写 10，两台机器实际不一样却没人看得出来。
"""
import json
import os
import threading

LOCK = threading.Lock()
_CACHE = {"mtime": 0.0, "data": {}}

DEFAULT = {
    # 脑子
    "agent_loop": True,          # 开不开 agent 模式（模型在前，代码当执行器）
    "confirm_sms": True,         # 记完账是否回一条短信确认
    "code_timeout_sec": 8,       # 两码输入等待
    "max_tool_rounds": 2,        # 一轮里最多查几次工具
    "memory_recent": 8,          # 短信带进模型的最近几条
    "history_len": 10,           # 模型能看到的最近几轮
    # 通话
    "call_hard_max_sec": 900,    # 通话硬上限（信令断了的兜底）
    "hangup_silence_sec": 10,    # 外呼念完后，连续多久没声音就挂
    "rtp_timeout_sec": 20,       # 多久收不到 RTP 就认为信令已断
    "quiet_hours": "22:00-08:00,12:00-14:00",   # 免打扰时段，不往外打电话
    # 互打（机器人之间验线）
    "peer_local": True,          # 用一个 Contact 写死本机的账号互打
    "peer_max_sec": 300,         # 互打最长几秒
    "peer_max_turns": 3,         # 互打几个来回就收线
    "peer_idle_sec": 15,         # 互打两边都没声多久就收线（对面想事情要 8~10 秒，别抢答）
    # 短信
    "sms_dedupe_sec": 90,        # 同号同文多久内只处理一次
    "send_dedupe_sec": 20,       # 同号同文多久内不重复发
    # 录音与自学
    "rec_keep_hours": 24,        # 这么新的录音不许动，留给模型自己决定删哪天
    "learn_delay_sec": 300,      # 开机多久后开始自学
    "learn_gap_sec": 1200,       # 自学两轮间隔
    "task_tick_sec": 60,         # 定时任务扫描周期
    "reload_agent": True,        # HUP/reload 时是否刷新本事清单
    # 本机兜底（远端不通时才用；镜像 2.11 起默认不带这些模型）
    "asr_local_model": "",       # 空 = 用 /opt/voice/models 下的 ggml
    "asr_threads": 2,
    "asr_timeout_sec": 8,
}

# 环境变量优先：老 .env 里的写法继续有效
ENV = {
    "agent_loop": "VOICE_AGENT_LOOP",
    "confirm_sms": "VOICE_CONFIRM_SMS",
    "code_timeout_sec": "VOICE_CODE_TIMEOUT",
    "max_tool_rounds": "VOICE_MAX_TOOL_ROUNDS",
    "memory_recent": "VOICE_MEMORY_RECENT",
    "history_len": "VOICE_HISTORY_LEN",
    "call_hard_max_sec": "SIP_CALL_HARD_MAX",
    "hangup_silence_sec": "SIP_HANGUP_SILENCE",
    "rtp_timeout_sec": "SIP_RTP_TIMEOUT",
    "quiet_hours": "VOICE_QUIET_HOURS",
    "peer_local": "VOICE_PEER_LOCAL",
    "peer_max_sec": "VOICE_PEER_MAX_SEC",
    "peer_max_turns": "VOICE_PEER_MAX_TURNS",
    "peer_idle_sec": "VOICE_PEER_IDLE_SEC",
    "sms_dedupe_sec": "VOICE_SMS_DEDUPE",
    "send_dedupe_sec": "VOICE_SEND_DEDUPE",
    "rec_keep_hours": "VOICE_REC_KEEP_HOURS",
    "learn_delay_sec": "VOICE_LEARN_DELAY",
    "learn_gap_sec": "VOICE_LEARN_GAP",
    "task_tick_sec": "TASK_TICK",
    "reload_agent": "VOICE_RELOAD_AGENT",
    "asr_local_model": "VOICE_ASR_MODEL",
    "asr_threads": "VOICE_ASR_THREADS",
    "asr_timeout_sec": "VOICE_ASR_TIMEOUT",
}


def data_dir():
    return os.environ.get("VOICE_DATA_DIR") or "/opt/voice/data"


def path():
    return os.path.join(data_dir(), "tune.json")


def _load():
    """读 data/tune.json，按 mtime 缓存：手改文件不用重启。"""
    p = path()
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return {}
    if _CACHE["mtime"] == mt:
        return _CACHE["data"]
    try:
        d = json.load(open(p, encoding="utf-8"))
        if not isinstance(d, dict):
            d = {}
    except Exception as e:
        print("[behave] tune.json 读不动（%s），按默认来" % e, flush=True)
        d = {}
    _CACHE.update(mtime=mt, data=d)
    return d


def _coerce(key, v):
    d = DEFAULT.get(key)
    if isinstance(d, bool):
        if isinstance(v, bool):
            return v
        return str(v).strip().lower() in ("1", "true", "on", "yes", "开", "是")
    if isinstance(d, int) and not isinstance(d, bool):
        try:
            return int(float(v))
        except Exception:
            return d
    if isinstance(d, float):
        try:
            return float(v)
        except Exception:
            return d
    return "" if v is None else str(v)


def get(key):
    env = ENV.get(key)
    if env:
        raw = os.environ.get(env)
        if raw is not None and str(raw).strip() != "":
            return _coerce(key, raw)
    d = _load()
    if key in d:
        return _coerce(key, d[key])
    return DEFAULT[key]


def all_values():
    return {k: get(k) for k in DEFAULT}


def set_many(d):
    """合并写回 tune.json。只收认识的键，写坏了下次启动会退回默认。"""
    bad = [k for k in d if k not in DEFAULT]
    if bad:
        raise KeyError("不认识这些键：%s" % ", ".join(bad))
    p = path()
    with LOCK:
        cur = {}
        try:
            cur = json.load(open(p, encoding="utf-8"))
            if not isinstance(cur, dict):
                cur = {}
        except Exception:
            cur = {}
        cur.update({k: _coerce(k, v) for k, v in d.items()})
        try:
            os.makedirs(os.path.dirname(p), exist_ok=True)
        except Exception:
            pass
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cur, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, p)
    _CACHE.update(mtime=0.0, data={})
    return cur


def report():
    vals = all_values()
    src = {}
    for k in DEFAULT:
        env = ENV.get(k)
        if env and str(os.environ.get(env) or "").strip() != "":
            src[k] = "env:%s" % env
        elif k in _load():
            src[k] = "tune.json"
        else:
            src[k] = "默认"
    return {
        "file": path(),
        "exists": os.path.exists(path()),
        "values": vals,
        "source": src,
        "note": "改 tune.json 会立刻读到；agent_loop / task_tick_sec 这类开机就读的，"
                "改完要 POST /reload?force=1。",
    }
