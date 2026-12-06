# -*- coding: utf-8 -*-
"""繁体转简体 —— 只做一件事，但必须做对。

为什么需要：模型（deepseek-v4-pro-9b-heretic）会随机飘成繁体，同一个 prompt
下 1004 出简体、1005 出繁体。在系统提示里写"用简体"并不管用，实测三次都还是
「今天吃什麼我還沒決定」。所以改成出口处确定性转换。

字典是 OpenCC 的 TSCharacters.txt（5062 个繁体字，每行 `繁<TAB>简1 简2…`），
随 app 目录走，不依赖 python 包、不联网、不占内存（建一次 dict 就完）。
只做单字映射，不做词组（TSPhrases）：机器人回复都是口语短句，单字够用，
而且词组表会引入「乾/干」这类一对多的误改风险。

一行一个方向：繁体 -> 简体。原文里本来就是简体的字一个不动。
"""
import os

_DICT = None
_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "ts_characters.txt")


def _table():
    global _DICT
    if _DICT is not None:
        return _DICT
    m = {}
    try:
        with open(_PATH, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split("\t")
                if len(parts) < 2:
                    continue
                k = parts[0].strip()
                v = parts[1].split()
                if len(k) == 1 and v and v[0]:
                    m[ord(k)] = v[0]
    except Exception as e:  # 字典丢了也不能让机器人哑掉
        print("[voice] [zh] 字典加载失败：%s" % e, flush=True)
    _DICT = m
    return _DICT


def to_simplified(text):
    if not text:
        return text
    m = _table()
    return text.translate(m) if m else text


def has_traditional(text):
    if not text:
        return False
    return any(ord(c) in _table() for c in text)
