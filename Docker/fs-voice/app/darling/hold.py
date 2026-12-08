"""等待时的声音：底噪打底，超时才加一句口播。

不是为了好听，是为了证明"线没断"。所以宁可轻，不可响。
触发阈值把"感知不到"和"显得卡"分开：1.2 秒以内什么都不放。
"""
import os
import random

SR = 8000
FRAME = 320                      # 320 字节 = 10ms（和 sip_bot 的切帧粒度对齐）
DELAY = float(os.environ.get("VOICE_HOLD_DELAY", "1.2"))
# 底噪默认关：宁可静音，也不要让人听见"嗡嗡"。要开就把 VOICE_HOLD_DB 设成 -40 之类
_RAW_DB = (os.environ.get("VOICE_HOLD_DB", "off") or "off").strip().lower()
NOISE = _RAW_DB not in ("", "off", "0", "none", "no", "false")
try:
    DB = float(_RAW_DB) if NOISE else float("-40")
except ValueError:
    DB, NOISE = -40.0, False
# 2026-12-09 用户：不用垫话，等一等不要紧。默认不播；要开就设 VOICE_HOLD_PROMPT_AT=6
PROMPT_AT = float(os.environ.get("VOICE_HOLD_PROMPT_AT", "0"))
PROMPT_TEXT = (os.environ.get("VOICE_HOLD_PROMPT", "") or "我查一下，稍等。").strip()
SEAM = 400                       # 接缝交叉淡化 50ms，避免循环处"咔"一声

_table = b""
PROMPT_PCM = b""                 # 启动时预热合成，别等到要用才 TTS


def _amp(db):
    return max(1, int(32767 * (10 ** (db / 20.0))))


def _build(seconds=2.0, db=None):
    """低通滤过的噪声。纯随机白噪像电流声，滤一下更像线路底噪。"""
    n = int(SR * seconds)
    a = _amp(DB if db is None else db)
    rnd = random.Random(20261202)
    out = [0.0] * n
    prev = 0.0
    for i in range(n):
        prev = prev * 0.93 + (rnd.random() * 2 - 1) * 0.07
        out[i] = prev
    peak = max(1e-9, max(abs(x) for x in out))
    scale = a / peak
    ints = [int(x * scale) for x in out]
    # 头尾交叉淡化，循环才不会有硬边
    for i in range(SEAM):
        w = i / float(SEAM)
        ints[i] = int(ints[i] * w + ints[n - SEAM + i] * (1 - w))
    import array
    buf = array.array("h", ints)
    return buf.tobytes()


def table():
    global _table
    if not NOISE:
        return b""
    if not _table:
        _table = _build()
    return _table


def frame(i):
    """第 i 个 10ms 帧（320 字节，循环取，永不越界）。"""
    t = table()
    if not t:
        return b""
    n = len(t)
    start = (i * FRAME) % n
    chunk = t[start:start + FRAME]
    if len(chunk) < FRAME:                     # 尾巴接回头部
        chunk += t[:FRAME - len(chunk)]
    return chunk


def cycles():
    return max(1, len(table()) // FRAME)
