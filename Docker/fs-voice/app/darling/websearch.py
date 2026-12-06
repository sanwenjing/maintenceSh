# -*- coding: utf-8 -*-
"""查资料：Bing 搜一下，抽出标题和摘要，交给模型压成人话。

为什么不用第三方搜索 API：要 key 要钱，出问题还得求人。
为什么不用百度：直接返回反爬页，2689 字节，什么都抽不出来。
为什么不引解析库：容器里没有 bs4/lxml，正则够用，坏了也看得懂。

已知限制：
- 走的是 cn.bing.com，按当地法规部分结果不会显示，个别问题会查得偏窄。
- 只读第一条结果的文本，不追进去抓网页——电话里等不起。
"""
import html as htmllib
import re
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
MAX_BODY = 900000


def _fetch(url, timeout=10):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Accept": "text/html,application/xhtml+xml",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read(MAX_BODY)
    try:
        return raw.decode("utf-8")
    except Exception:
        return raw.decode("gbk", "ignore")


def _text(s):
    s = re.sub(r"<[^>]+>", "", s or "")
    s = htmllib.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def _blocks(page):
    """按 b_algo 切块：Bing 的标签闭合不严格，拿下一个块当边界。
    注意 class 可能写成 class=" b_algo"（带前导空格），不能死抠完全相等。"""
    pos = [m.start() for m in re.finditer(r'<li class="[^"]*\bb_algo\b', page)]
    out = []
    for i, p in enumerate(pos[:8]):
        end = pos[i + 1] if i + 1 < len(pos) else min(p + 20000, len(page))
        out.append(page[p:end])
    return out


_PREFIX = re.compile(
    r"^(?:帮我|给我|替我|麻烦|请问|你|我想|想问一下|问一下)?\s*"
    r"(?:查一下|查查|查下|搜一下|搜搜|搜下|了解一下|查|搜)\s*")


def clean_q(q):
    """把「帮我查一下」这类话头切掉再搜。
    带着话头搜，搜索引擎会把「帮我」「最近」当关键词，结果全是无关的东西。"""
    q = (q or "").strip()
    q = _PREFIX.sub("", q)
    return q.strip(" ，。？！?!、…")


def query(q, limit=5, timeout=10):
    """返回 [{'title','snippet','url'}]；查不到返回空表，不抛异常。"""
    q = clean_q(q)
    if not q:
        return []
    url = "https://cn.bing.com/search?q=%s&setlang=zh-CN" % urllib.parse.quote(q)
    try:
        page = _fetch(url, timeout=timeout)
    except Exception:
        return []
    rows = []
    for b in _blocks(page):
        m = re.search(r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', b, re.S)
        if not m:
            continue
        title = _text(m.group(2))
        if not title:
            continue
        sm = (re.search(r'<p class="b_lineclamp\d"[^>]*>(.*?)</p>', b, re.S)
              or re.search(r'<div class="b_caption">.*?<p[^>]*>(.*?)</p>', b, re.S))
        snippet = _text(sm.group(1)) if sm else ""
        snippet = re.sub(r"(阅读更多|查看更多|\.{3,}|…+)\s*$", "", snippet).strip()
        rows.append({"title": title, "snippet": snippet[:450], "url": m.group(1)})
        if len(rows) >= limit:
            break
    return rows


_TAG = re.compile(r"<(script|style|noscript)[^>]*>.*?</\1>", re.S | re.I)


def page_text(url, timeout=6, limit=1500):
    """抓一页正文。页面抓不到、要登录、被 403 都返回空串，不许让它把整条答案拖垮。"""
    try:
        html = _fetch(url, timeout)
    except Exception:
        return ""
    if not html:
        return ""
    html = _TAG.sub(" ", html)
    raw = re.sub(r"<[^>]+>", "\n", html)
    raw = htmllib.unescape(raw)
    # 短行多半是导航、按钮、面包屑；正文段落一行都十几个字以上
    lines = [re.sub(r"\s+", " ", x).strip() for x in raw.split("\n")]
    lines = [x for x in lines if len(x) >= 12]
    return " ".join(lines)[:limit]


def digest(q, limit=5, timeout=10, bodies=2, body_timeout=5):
    """给模型看的材料：编号 + 标题 + 摘要，前几条再带上正文开头。
    只有标题和摘要经常答不出具体数字，正文才是真材料；但只抓前几条，电话里等不起。"""
    rows = query(q, limit=limit, timeout=timeout)
    if not rows:
        return ""
    out = []
    for i, r in enumerate(rows[:limit], 1):
        line = "%d. %s" % (i, r["title"])
        if r.get("snippet"):
            line += "：" + r["snippet"]
        if i <= bodies:
            body = page_text(r["url"], timeout=body_timeout)
            if body:
                line += "\n   正文：" + body[:1200]
        out.append(line)
    return "\n".join(out)
