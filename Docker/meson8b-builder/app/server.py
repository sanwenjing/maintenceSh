#!/usr/bin/env python3
"""玩客云固件构建站 —— 单容器版，纯标准库实现。

职责：读 recipes.json 出配方页 -> 收勾选 -> 单线程队列跑 ImageBuilder -> 产物可下载。
所有持久化都在 /data 下（宿主挂载），容器本身无状态。
"""
import html
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
import urllib.request

import authn
import webui
from webui import (render_api_doc, render_keys_page, render_login_page,
                   render_password_page, render_recover_page, render_setup_page,
                   render_username_page)

APP_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", "/data")
IB_DIR = os.path.join(DATA_DIR, "ib")
# 底座：legacy = 我们自己 6.18 内核那套；kwrt = 照 openwrt.ai 的做法（6.12 内核 + 它编的 rtw88 + 首启探测无线）
STACK = (os.environ.get("STACK") or "legacy").strip().lower()
KWRT_DIR = os.path.join(DATA_DIR, "kwrt")
if STACK == "kwrt":
    IB_DIR = KWRT_DIR
OUT_DIR = os.path.join(DATA_DIR, "out")
TMP_DIR = os.path.join(DATA_DIR, "tmp")
JOBS_DIR = os.path.join(DATA_DIR, "jobs")
# 任务日志上限：每任务 10MB（超过原地截断留尾部）；最多保留最近 20 个日志（reclaim/启动时清理）
JOB_LOG_MAX_BYTES = 10 * 1024 * 1024
JOB_LOG_KEEP = 20
TEMPLATE_DIR = os.path.join(DATA_DIR, "template")
TEMPLATE = os.path.join(TEMPLATE_DIR, "meson8b-burn-template.img.gz")
STATIC_DIR = os.path.join(DATA_DIR, "static")
BURN_SCRIPT = os.path.join(DATA_DIR, "build_burn.py")
PORT = int(os.environ.get("PORT", "8000"))
BUILD_ID = os.environ.get("BUILD_ID", "") or ""
BUILD_COMMIT = os.environ.get("BUILD_COMMIT", "") or ""
BUILD_TIME = os.environ.get("BUILD_TIME", "") or ""
VERSION = BUILD_ID or "0.10.2"


def _pretty_time(raw):
    """构建时写进来的 ISO 时间 -> 「12-13 08:20」；解析不了就原样给回去。"""
    raw = (raw or "").strip()
    if not raw:
        return ""
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.astimezone().strftime("%m-%d %H:%M")
    except Exception:  # noqa: BLE001
        return raw


# 页面上显示的版本：优先用构建时烧进镜像的 BUILD_ID，没注入才退回代码里的 VERSION
SHOW_VER = ("v" + BUILD_ID) if BUILD_ID and BUILD_ID != "dev" else ("v" + VERSION)
SHOW_TIME = _pretty_time(BUILD_TIME)
SHOW_COMMIT = BUILD_COMMIT if BUILD_COMMIT and BUILD_COMMIT != "unknown" else ""
VER_TIP = "镜像 %s" % (BUILD_ID or VERSION)
if SHOW_COMMIT:
    VER_TIP += " · commit %s" % SHOW_COMMIT
if SHOW_TIME:
    VER_TIP += " · 构建于 %s" % SHOW_TIME

for d in (OUT_DIR, TMP_DIR, JOBS_DIR):
    os.makedirs(d, exist_ok=True)

RECIPES = json.load(open(os.path.join(APP_DIR, "recipes.json"), encoding="utf-8"))
ITEMS = {it["id"]: it for g in RECIPES["groups"] for it in g["items"]}
GROUPS = {g["id"]: g for g in RECIPES["groups"]}
PRESETS = []
for _p in (RECIPES.get("presets") or []):
    _pids = [x for x in (_p.get("items") or []) if x in ITEMS]
    if _p.get("id"):
        PRESETS.append({"id": str(_p["id"]), "name": str(_p.get("name") or _p["id"]),
                        "desc": str(_p.get("desc") or ""), "items": _pids})


def _load_changelog():
    path = os.path.join(APP_DIR, "changelog.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, list) else []
    except Exception as exc:  # noqa: BLE001
        print("[boot] changelog.json 读取失败：%r" % exc, flush=True)
        return []


CHANGELOG = _load_changelog()
CUSTOM_DEFAULTS = dict(RECIPES.get("defaults") or {})
TEMPLATE_NAME = RECIPES.get("template") or os.path.basename(TEMPLATE)
TEMPLATE = os.path.join(TEMPLATE_DIR, TEMPLATE_NAME)


def changelog_current():
    cur = BUILD_ID or VERSION
    for entry in CHANGELOG:
        if str(entry.get("version") or "") == cur:
            return entry
    return None


def _js_json(obj):
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


def render_ver_pop():
    """页头版本号悬停时的小浮层：只放本版摘要，完整记录点击弹窗看。"""
    cur = changelog_current()
    meta = " · ".join(x for x in (
        ("commit " + html.escape(SHOW_COMMIT)) if SHOW_COMMIT else "",
        ("构建于 " + html.escape(SHOW_TIME)) if SHOW_TIME else "") if x)
    if cur:
        title = html.escape(str(cur.get("title") or ("v" + str(cur.get("version")))))
        date = str(cur.get("date") or "")
        if date:
            title += ' <span class="mut" style="font-weight:400;font-size:12px">%s</span>' % html.escape(date)
        items = [str(x) for x in (cur.get("changes") or [])]
        lis = "".join("<li>%s</li>" % html.escape(x) for x in items[:4])
        more = ""
        if len(items) > 4:
            more = '<div class="vh">还有 %d 条，点击版本号看全部</div>' % (len(items) - 4)
        return ('<span class="vt">%s</span><ul>%s</ul>%s'
                '<div class="vh">%s点击版本号查看完整改动记录</div>'
                % (title, lis, more, meta + (" · " if meta else "")))
    tip = "这一版还没有登记改动记录"
    if meta:
        tip += " · " + meta
    return '<span class="vt">%s</span><div class="vh">点击版本号查看历史版本改动</div>' % html.escape(tip)

import re as _re

IP_RE = _re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")


def clean_custom(raw):
    """校验页面上那四项设置。返回 (值, 错误信息)。宁可拦住，也别把坏值写进固件。"""
    raw = raw or {}
    out = {
        "lan_ip": str(raw.get("lan_ip") or CUSTOM_DEFAULTS.get("lan_ip") or "192.168.23.1").strip(),
        "root_password": str(raw.get("root_password") or CUSTOM_DEFAULTS.get("root_password") or "admin"),
        "wifi_ssid": str(raw.get("wifi_ssid") or "").strip(),
        "wifi_key": str(raw.get("wifi_key") or CUSTOM_DEFAULTS.get("wifi_key") or "12345678"),
        "brand": str(raw.get("brand") or CUSTOM_DEFAULTS.get("brand") or "OpenWrt").strip(),
    }
    m = IP_RE.match(out["lan_ip"])
    if not m or any(not 0 <= int(x) <= 255 for x in m.groups()):
        return None, "后台地址不是合法 IPv4：%s" % out["lan_ip"]
    if out["lan_ip"].startswith("0."):
        return None, "后台地址不能是 0.x.x.x"
    if not 1 <= len(out["root_password"]) <= 64 or "'" in out["root_password"]:
        return None, "后台密码 1–64 个字符，且不能含单引号"
    if len(out["wifi_ssid"]) > 32 or "'" in out["wifi_ssid"]:
        return None, "WiFi 名称最多 32 字节，且不能含单引号"
    if out["wifi_key"] and (not 8 <= len(out["wifi_key"]) <= 63 or "'" in out["wifi_key"]):
        return None, "WiFi 密码要 8–63 个字符，且不能含单引号"
    if not _re.match(r"^[A-Za-z0-9][A-Za-z0-9_.\- ]{0,15}$", out["brand"]):
        return None, "品牌/主机名前缀只允许字母/数字/下划线/点/减号/空格，1-16 个字符"
    return out, None

_lock = threading.Lock()
_jobs = {}
_queue = []
_worker_started = False

_avail_cache = {"mtime": None, "set": set()}


ONLINE_DIR = os.path.join(DATA_DIR, "onlineidx")
ONLINE_TTL = 6 * 3600
_online_cache = {"t": 0.0, "set": set()}


def feed_sources():
    """底座 repositories.conf 里的每个 src，就是构建时真正会去找包的地方。

    别自己写死 URL：kmod 在 targets/<board>/<kver> 那条，luci/i18n 在 luci，
    dockerd 这类只在 kiddin9。少一条就会把能装的包判成缺包。
    """
    out = []
    conf = os.path.join(IB_DIR, "repositories.conf")
    try:
        with open(conf, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line.startswith("src "):
                    continue
                parts = line.split()
                if len(parts) >= 3 and parts[2].startswith("http"):
                    out.append((parts[1], parts[2]))
    except OSError:
        pass
    return out


def online_packages():
    """把底座所有远端源里的包名拉下来合并（每条缓存 6 小时，拉不到用旧缓存）。"""
    now = time.time()
    if _online_cache["set"] and now - _online_cache["t"] < 3600:
        return _online_cache["set"]
    try:
        os.makedirs(ONLINE_DIR, exist_ok=True)
    except OSError:
        pass
    names = set()
    for name, url in feed_sources():
        fn = os.path.join(ONLINE_DIR, name + ".txt")
        fresh = os.path.isfile(fn) and (now - os.path.getmtime(fn)) < ONLINE_TTL
        if not fresh:
            got = False
            for suffix in ("Packages", "Packages.gz"):
                try:
                    with urllib.request.urlopen("%s/%s" % (url, suffix), timeout=25) as r:
                        data = r.read()
                    if suffix.endswith(".gz"):
                        data = gzip.decompress(data)
                    open(fn, "wb").write(data)
                    got = True
                    break
                except Exception as e:
                    print("[onlineidx] %s %s 拉取失败：%s" % (name, suffix, e), flush=True)
            if not got and not os.path.isfile(fn):
                continue
        if os.path.isfile(fn):
            try:
                with open(fn, encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if line.startswith("Package:"):
                            names.add(line.split(":", 1)[1].strip())
            except OSError:
                pass
    if names:
        _online_cache["t"] = now
        _online_cache["set"] = names
    return names


_idx_cache = {}


def _names_from_index(path):
    """读一个 Packages 索引里的包名（按 mtime 缓存）。"""
    try:
        mt = os.path.getmtime(path)
    except OSError:
        return set()
    hit = _idx_cache.get(path)
    if hit and hit[0] == mt:
        return hit[1]
    names = set()
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.startswith("Package:"):
                    names.add(line.split(":", 1)[1].strip())
    except OSError:
        pass
    _idx_cache[path] = (mt, names)
    return names


def available_packages():
    """底座本地 packages 索引 ∪ repositories.conf 里所有远端源的包名。

    底座目录里只有目标侧 kmod 加预置 ipk；luci、主题、i18n、dockerd 这些在远端源里。
    只查本地会误报"缺包"，把 /data/ib 里另一套内核编的包算进来又会误报"能装"。
    """
    names = set(_names_from_index(os.path.join(IB_DIR, "packages", "Packages")))
    names |= online_packages()
    return names


# ---- 专家模式：全量包元数据、搜索与依赖预览 ----
PKG_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9+._-]{0,127}$")
BUILTIN_DEPS = {"kernel", "libc"}
_pkgmeta_cache = {"key": None, "meta": {}, "provides": {}}
_META_FIELDS = ("Package", "Depends", "Provides", "Conflicts",
                "Installed-Size", "Description", "Section")


def _meta_files():
    """本地目标包索引 + 每个远端源的缓存索引（和 available_packages 同一口径）。"""
    paths = []
    local = os.path.join(IB_DIR, "packages", "Packages")
    if os.path.isfile(local):
        paths.append(local)
    for name, _url in feed_sources():
        fp = os.path.join(ONLINE_DIR, name + ".txt")
        if os.path.isfile(fp) and fp not in paths:
            paths.append(fp)
    return paths


def package_meta():
    """读 Packages 索引里的包名、依赖、提供者与体积（按文件 mtime/size 缓存）。"""
    paths = _meta_files()
    try:
        key = tuple((p, os.path.getmtime(p), os.path.getsize(p)) for p in paths)
    except OSError:
        key = None
    if key and key == _pkgmeta_cache["key"]:
        return _pkgmeta_cache["meta"], _pkgmeta_cache["provides"]
    meta = {}
    for path in paths:
        cur = None
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    line = raw.rstrip("\r\n")
                    if not line.strip():
                        if cur and cur.get("Package") and cur["Package"] not in meta:
                            meta[cur["Package"]] = cur
                        cur = None
                        continue
                    if line[0] in (" ", "\t"):
                        continue
                    if ":" not in line:
                        continue
                    k, v = line.split(":", 1)
                    if k in _META_FIELDS:
                        if cur is None:
                            cur = {}
                        cur[k] = v.strip()
                if cur and cur.get("Package") and cur["Package"] not in meta:
                    meta[cur["Package"]] = cur
        except OSError:
            continue
    provides = {}
    for name, d in meta.items():
        for part in (d.get("Provides") or "").split(","):
            prov = part.strip().split("(")[0].split()[0] if part.strip() else ""
            if prov and prov != name:
                provides.setdefault(prov, []).append(name)
    _pkgmeta_cache["key"] = key
    _pkgmeta_cache["meta"] = meta
    _pkgmeta_cache["provides"] = provides
    return meta, provides


def search_packages(query, limit=60):
    """按包名/英文描述搜索全部可用包；返回精简字段，避免把整份索引塞给前端。"""
    q = (query or "").strip().lower()
    if len(q) < 2:
        return []
    q = q[:64]
    meta, _provides = package_meta()
    hits = []
    for name, d in meta.items():
        nl = name.lower()
        desc = re.sub(r"\s+", " ", (d.get("Description") or "")).strip()
        dl = desc.lower()
        if q == nl:
            rank = 0
        elif nl.startswith(q):
            rank = 1
        elif q in nl:
            rank = 2
        elif q in dl:
            rank = 3
        else:
            continue
        try:
            size = int(d.get("Installed-Size") or 0)
        except ValueError:
            size = 0
        hits.append((rank, len(name), name,
                     {"name": name, "desc": desc[:160],
                      "size": size, "section": d.get("Section") or ""}))
    hits.sort(key=lambda x: (x[0], x[1], x[2]))
    return [x[3] for x in hits[:limit]]


def clean_pkg_list(raw, maxn=120, label="extra_packages"):
    if raw is None:
        return [], None
    if not isinstance(raw, list):
        return None, "%s 要是数组" % label
    out = []
    for x in raw:
        if not isinstance(x, str):
            return None, "包名要是字符串"
        x = x.strip()
        if not x:
            continue
        if x.startswith("-"):
            return None, "专家模式只收包名，固定排除项由构建站统一处理"
        if not PKG_NAME_RE.match(x):
            return None, "非法包名：%s" % x[:40]
        if x not in out:
            out.append(x)
    if len(out) > maxn:
        return None, "专家模式最多选 %d 个包" % maxn
    return out, None


def resolve_pkg_deps(selected, existing=None):
    """给专家模式做依赖闭包预览（读 Packages 的 Depends/Provides）。

    只是预览：最终装包仍交给 ImageBuilder/opkg；解析不到的可选/虚拟依赖列在 missing，
    真正的缺包（顶层包不在包源）由 prepare_build 再拦一次。
    """
    meta, provides = package_meta()
    if not meta:
        return {"ok": False, "selected": selected, "resolved": [], "extra": [],
                "missing": [], "total_kb": 0, "error": "包索引还没准备好"}
    existing_set = set(existing or [])
    missing, seen, order = [], set(), []
    queue = list(selected)
    while queue:
        name = queue.pop(0)
        if not name or name in seen or name in existing_set or name in BUILTIN_DEPS:
            continue
        seen.add(name)
        d = meta.get(name)
        if d is None:
            provs = provides.get(name)
            if provs:
                queue.append(sorted(provs)[0])
                continue
            if name not in missing:
                missing.append(name)
            continue
        order.append(name)
        for part in (d.get("Depends") or "").split(","):
            part = part.strip()
            if not part:
                continue
            alts = [a.strip() for a in part.split("|") if a.strip()]
            chosen = None
            for alt in alts:
                base = alt.split("(")[0].split()[0].strip() if alt else ""
                if not base:
                    continue
                if base in BUILTIN_DEPS or base in seen or base in existing_set \
                        or base in meta or base in provides:
                    chosen = base
                    break
            if chosen is None:
                nm = alts[0].split("(")[0].split()[0].strip() if alts else ""
                if nm and nm not in missing:
                    missing.append(nm)
            elif chosen not in BUILTIN_DEPS:
                queue.append(chosen)
    selected_set = set(selected)
    extra = [n for n in order if n not in selected_set]
    total_kb = 0
    for n in order:
        try:
            total_kb += int((meta.get(n) or {}).get("Installed-Size") or 0)
        except ValueError:
            pass
    return {"ok": True, "selected": selected, "resolved": order, "extra": extra,
            "missing": missing, "total_kb": total_kb}


def missing_for(item_id):
    have = available_packages()
    if not have:
        return None  # 包源还没挂上，不做判断
    return [p for p in ITEMS[item_id]["packages"] if p not in have]


def _now():
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")


_sha_cache = {}


def sha256_of(path):
    """算一次缓存住（按 mtime+size），别每次打开页面都把 47MB 模板读一遍。"""
    st = os.stat(path)
    key = (path, st.st_mtime, st.st_size)
    if key not in _sha_cache:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for buf in iter(lambda: fh.read(1 << 20), b""):
                h.update(buf)
        _sha_cache[key] = h.hexdigest()
    return _sha_cache[key]


def static_files():
    """页面上给用户直接下载的第三方工具（烧录工具等），放 /data/static 就行。"""
    out = []
    if not os.path.isdir(STATIC_DIR):
        return out
    for name in sorted(os.listdir(STATIC_DIR)):
        fp = os.path.join(STATIC_DIR, name)
        if not os.path.isfile(fp) or not name.lower().endswith((".exe", ".zip", ".7z", ".msi")):
            continue
        out.append({"name": name, "size": os.path.getsize(fp), "sha256": sha256_of(fp)})
    return out


def collect_packages(selected, extra=None):
    pkgs = list(RECIPES["base_packages"])
    for gid, g in GROUPS.items():
        picked = [i for i in selected if i in [x["id"] for x in g["items"]]]
        if g.get("mode") == "single":
            picked = picked[:1]
        for iid in picked:
            pkgs.extend(ITEMS[iid]["packages"])
    for p in (extra or []):
        pkgs.append(p)
    excluded = set(RECIPES["exclude_packages"])
    seen, out = set(), []
    for p in pkgs:
        if p in excluded:
            continue
        if p not in seen:
            seen.add(p)
            out.append(p)
    negative = ["-" + p for p in RECIPES["exclude_packages"]]
    return out + negative


def _shadow_sed(pw):
    """首启改 root 密码：直接改 /etc/shadow 里 root 那行的哈希。
    kwrt 底座的 busybox 没编 passwd applet，busybox passwd 会静默失败（0.13.2 的教训）。"""
    import crypt
    h = crypt.crypt(str(pw).replace("'", ""), crypt.mksalt(crypt.METHOD_SHA256))
    return "sed -i 's|^root:[^:]*:|root:%s:|' /etc/shadow" % h


def _hostname_lines(prefix):
    """首启生成唯一主机名：<前缀>-<网卡MAC后6位>；读不到网卡 MAC 时退回前缀。
    只写 UCI + commit，绝不在这里调用 /etc/init.d/system reload：首启 uci-defaults
    跑在 S10boot 阶段，调用运行期 init 脚本会走 procd 锁/服务路径，0.13.21 因此
    刷机后红灯闪起不来；随后正常开机的 S10system 会把主机名应用到内核。"""
    return [
        "_pfx='%s'" % prefix.replace("'", ""),
        "_mac=$(cat /sys/class/net/eth0/address 2>/dev/null | tr -d ':')",
        "[ -z \"$_mac\" ] && _mac=$(cat /sys/class/net/br-lan/address 2>/dev/null | tr -d ':')",
        "[ -n \"$_mac\" ] && _mac=$(printf '%s' \"$_mac\" | cut -c7-12 | tr 'a-f' 'A-F')",
        "if [ -n \"$_mac\" ]; then _host=\"$_pfx-$_mac\"; else _host=\"$_pfx\"; fi",
        "uci -q set system.@system[0].hostname=\"$_host\"",
        "uci -q commit system",
    ]


def build_overlay_kwrt(job):
    """kwrt 底座的文件层：底座自带的默认文件 + 按本次勾选改的地址/密码/无线。
    无线沿用 kwrt 的做法：不写死 path，首启 wifi config 探测后再配。"""
    c = job.get("custom") or {}
    src = os.path.join(DATA_DIR, "kwrt-files")
    root = os.path.join(OUT_DIR, job["id"], "files")
    if os.path.isdir(root):
        shutil.rmtree(root)
    if os.path.isdir(src):
        shutil.copytree(src, root)
    else:
        os.makedirs(root, exist_ok=True)
    ud = os.path.join(root, "etc", "uci-defaults")
    os.makedirs(ud, exist_ok=True)
    pw = c.get("root_password") or ""
    ssid = c.get("wifi_ssid") or "OpenWrt"
    # 版本标识：构建站版本 + commit 写进文件层；首启脚本 zz-buildstation-notice 把它拼到 os-release 的固件版本行
    rel_ver = BUILD_ID or VERSION
    if BUILD_COMMIT and BUILD_COMMIT != "unknown":
        rel_ver = "%s (%s)" % (rel_ver, BUILD_COMMIT)
    with open(os.path.join(root, "etc", "buildstation-release"), "w", encoding="utf-8") as fh:
        fh.write("buildstation %s\n" % rel_ver)
    # 给状态页「构建版本」行用：版本号 + commit + 镜像构建时间 + 本次出包 job id / 出包时间
    job_time = job.get("started") or job.get("created") or ""
    if job_time:
        try:
            job_time = datetime.strptime(job_time, "%Y-%m-%d %H:%M:%S").strftime("%m-%d %H:%M")
        except ValueError:
            pass
    binfo = {
        "version": BUILD_ID or VERSION,
        "commit": SHOW_COMMIT,
        "image_time": SHOW_TIME,
        "job": job.get("id") or "",
        "job_time": job_time,
    }
    with open(os.path.join(root, "etc", "buildstation.json"), "w", encoding="utf-8") as fh:
        json.dump(binfo, fh, ensure_ascii=False)
        fh.write("\n")
    key = c.get("wifi_key") or ""
    prefix = (c.get("brand") or "OpenWrt").strip().replace(" ", "-") or "OpenWrt"
    lines = ["#!/bin/sh", "# 由玩客云构建站生成（kwrt 底座）：%s" % job["id"],
             "uci -q get network.lan >/dev/null && uci -q set network.lan.ipaddr='%s'" % c["lan_ip"],
             "uci -q commit network"]
    lines.extend(_hostname_lines(prefix))
    lines.extend([
             # 主题：底座默认 mediaurlbase=/luci-static/bootstrap（argon 包虽在但没启用）。
             # 老站点要的是 Argon（暗色 Argon Dark → argon.@global[0].mode=dark）。
             "uci -q set luci.main.mediaurlbase='/luci-static/argon'",
             "uci -q set argon.@global[0].mode='dark'",
             "uci -q commit luci",
             "uci -q commit argon"])
    # ZeroTier：kwrt 底座默认 /etc/config/zerotier 里 enabled 0，服务虽然链接了 S90 但被禁用，
    # 装好 luci-app-zerotier 后页面能开但守护进程不跑。首启把 enabled 打开。
    lines.append("uci -q set zerotier.global.enabled='1'")
    lines.append("uci -q commit zerotier")
    # USB 上网卡（RNDIS/CDC）补挂看门狗：hotplug 漏事件也能在 20 秒内补上
    lines.append("[ -x /etc/init.d/tether-ensure ] && { /etc/init.d/tether-ensure enable >/dev/null 2>&1; /etc/init.d/tether-ensure start >/dev/null 2>&1; }")
    lines.append("exit 0")
    p = os.path.join(ud, "92-buildstation-defaults")
    open(p, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    os.chmod(p, 0o755)
    # root 密码要排在 99-default-settings 之后改：kwrt 底座的 /etc/uci-defaults/99-default-settings
    # 首启会跑 "(echo root; echo root) | passwd root" 把 root 密码重置成 root，
    # 0.13.4 实测 92 里改好的 shadow 被它覆盖（密码变回 root）。所以密码单独放一个
    # zz- 前缀的脚本，字典序排在 99-default-settings 之后。
    if pw:
        pw_lines = ["#!/bin/sh", "# 由玩客云构建站生成（kwrt 底座）：%s" % job["id"],
                    _shadow_sed(pw), "exit 0"]
        pp = os.path.join(ud, "zz-buildstation-rootpw")
        open(pp, "w", encoding="utf-8").write("\n".join(pw_lines) + "\n")
        os.chmod(pp, 0o755)
    # 无线：首启由 etc/uci-defaults/93-wifi-auto 读这份配置（有 5G 用 5G，没有才退 2.4G）
    wc = os.path.join(root, "etc", "wifi-defaults.conf")
    os.makedirs(os.path.dirname(wc), exist_ok=True)
    with open(wc, "w", encoding="utf-8") as fh:
        fh.write("SSID='%s'\nKEY='%s'\n" % (ssid.replace("'", ""), key.replace("'", "")))
    print("[overlay-kwrt] %s -> %s" % (c, root), flush=True)
    return root


def build_overlay(job):
    """把页面上配的后台地址 / root 密码 / WiFi 写成"首启生效"的文件层。

    路子跟 kwrt 一样：不写服务端逻辑，只往镜像里塞
      /etc/uci-defaults/99-onecloud-defaults   首启跑一次，改完就删
      /etc/init.d/wifiset + rc.d 软链          无线是 USB 网卡，插得晚也能补上
    ImageBuilder 用 FILES= 把这一层原样拷进 rootfs。
    """
    c = job.get("custom") or {}
    root = os.path.join(OUT_DIR, job["id"], "files")
    if os.path.isdir(root):
        shutil.rmtree(root)
    ud = os.path.join(root, "etc", "uci-defaults")
    os.makedirs(ud, exist_ok=True)

    lines = ["#!/bin/sh",
             "# 由玩客云构建站生成：%s" % job["id"],
             "# 首次启动执行一次，跑完会被 OpenWrt 自动删除",
             "uci -q set network.lan.ipaddr='%s/24'" % c["lan_ip"],
             "uci -q commit network"]
    pw = c.get("root_password")
    if pw:
        lines.append(_shadow_sed(pw))
    lines.append("exit 0")
    path = os.path.join(ud, "99-onecloud-defaults")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    os.chmod(path, 0o755)

    # 自动 AP（OCD-<MAC后6位>）+ USB 上网自动上游，一并写进文件层
    from netstack import write_netstack
    from brand import write_brand
    from systemfix import write_systemfix
    write_netstack(root, c.get("wifi_ssid") or "OpenWrt", c.get("wifi_key") or "")
    write_brand(root, c.get("brand") or "KIXIJO")
    write_systemfix(root)
    print("[overlay] %s -> %s" % (c, root), flush=True)
    return root


ROOT_EXT4 = os.path.join(
    IB_DIR, "build_dir/target-arm_cortex-a5+vfpv4_musl_eabi/linux-amlogic_meson8b/root.ext4")


def __rootfs_fix(job):
    """给 root.ext4 补 modules.dep / modules.alias（容器里没有 depmod）。"""
    if not os.path.isfile(ROOT_EXT4):
        print("[moduledep] 找不到 root.ext4，跳过", flush=True)
        return
    script = os.path.join(DATA_DIR, "moduledep.py")
    if not os.path.isfile(script):
        print("[moduledep] 脚本不在，跳过", flush=True)
        return
    mdir = os.path.join(IB_DIR, "build_dir/target-arm_cortex-a5+vfpv4_musl_eabi/linux-amlogic_meson8b")
    kver = ""
    for cand in ("6.18.67",):
        kver = cand
    print("[moduledep] %s %s" % (ROOT_EXT4, kver), flush=True)
    subprocess.call([sys.executable, script, ROOT_EXT4, kver], cwd=DATA_DIR)
    job["rootfs_override"] = ROOT_EXT4



def __seed_kernel():
    """ImageBuilder 树里没有内核镜像与 dtb，从 DATA_DIR/prebuilt 铺进构建目录。"""
    kdir = os.path.join(
        IB_DIR, "build_dir/target-arm_cortex-a5+vfpv4_musl_eabi/linux-amlogic_meson8b")
    src = os.path.join(DATA_DIR, "prebuilt")
    pairs = [
        (os.path.join(src, "thunder-onecloud-kernel.bin"),
         os.path.join(kdir, "thunder-onecloud-kernel.bin")),
        (os.path.join(src, "meson8b-onecloud.dtb"),
         os.path.join(kdir, "linux-6.18.67/arch/arm/boot/dts/amlogic/meson8b-onecloud.dtb")),
    ]
    for s_, d_ in pairs:
        if not os.path.isfile(s_):
            print("[seed] 缺 %s，跳过" % s_, flush=True)
            continue
        os.makedirs(os.path.dirname(d_), exist_ok=True)
        shutil.copy2(s_, d_)
        print("[seed] %s" % d_, flush=True)


ROOTFS_MIN_MB = 512


def __ensure_rootfs_size(need_mb=0):
    """IB 的 rootfs 分区大小写死在 .config 里。包一多就装不下（ext4_allocate 报 out of space）。
    保底 512M；需要更大就改这个值，改完当场生效（make 每次都重新读配置）。返回当前值 GB。"""
    cfg = os.path.join(IB_DIR, ".config")
    try:
        with open(cfg, encoding="utf-8") as fh:
            txt = fh.read()
    except OSError:
        return 0
    m = re.search(r"^CONFIG_TARGET_ROOTFS_PARTSIZE=(\d+)$", txt, re.M)
    cur = int(m.group(1)) if m else 0
    want = max(ROOTFS_MIN_MB, int(need_mb or 0))
    if cur >= want:
        return cur
    line = "CONFIG_TARGET_ROOTFS_PARTSIZE=%d" % want
    txt = (txt.replace(m.group(0), line) if m else txt + "\n" + line + "\n")
    tmp = cfg + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(txt)
    os.replace(tmp, cfg)
    print("[rootfs] 分区 %dM -> %dM" % (cur, want), flush=True)
    return want


def _trim_job_log(path):
    """超过上限就把文件原地截断，只留尾部；不换 inode。"""
    try:
        size = os.path.getsize(path)
    except OSError:
        return False
    if size <= JOB_LOG_MAX_BYTES:
        return False
    try:
        with open(path, "r+b") as fh:
            fh.seek(size - JOB_LOG_MAX_BYTES)
            tail = fh.read(JOB_LOG_MAX_BYTES)
            fh.seek(0)
            fh.write(tail)
            fh.truncate(len(tail))
            fh.flush()
        return True
    except OSError:
        return False


def _write_all(fd, data):
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        view = view[n:]


def _append_job_log(log_path, text, append=True):
    data = text if isinstance(text, bytes) else text.encode("utf-8", "replace")
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC)
    fd = os.open(log_path, flags, 0o644)
    try:
        _write_all(fd, data)
    finally:
        os.close(fd)
    _trim_job_log(log_path)


def _run_logged(cmd, log_path, env=None, cwd=None):
    """跑子进程，把 stdout+stderr 流式追加进任务日志；每块都检查上限并原地截断。"""
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, bufsize=0)
    fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        while True:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            _write_all(fd, chunk)
            _trim_job_log(log_path)
    finally:
        try:
            proc.stdout.close()
        except OSError:
            pass
        os.close(fd)
    return proc.wait()


def __make_image(cmd, log_path, env, append=False):
    _append_job_log(log_path, "$ cd %s && %s\n\n" % (IB_DIR, " ".join(cmd)), append=append)
    return _run_logged(cmd, log_path, env=env, cwd=IB_DIR)


def _run_job(job):
    job["status"] = "running"
    job["detail"] = "编译中"
    job["started"] = _now()
    job["started_ts"] = int(time.time())
    if STACK != "kwrt":
        __seed_kernel()
    _save_job(job)
    log_path = os.path.join(JOBS_DIR, job["id"] + ".log")
    job["log"] = log_path
    env = dict(os.environ)
    env["TMPDIR"] = TMP_DIR
    env["SOURCE_DATE_EPOCH"] = env.get("SOURCE_DATE_EPOCH") or "1735689600"
    cmd = [
        "make", "image",
        "PROFILE=" + RECIPES["profile"],
        "PACKAGES=" + " ".join(job["packages"]),
    ]
    overlay = (build_overlay_kwrt if STACK == "kwrt" else build_overlay)(job)
    if overlay:
        cmd.append("FILES=" + overlay)
    cur = 0 if STACK == "kwrt" else __ensure_rootfs_size()
    t0 = time.time()
    rc = __make_image(cmd, log_path, env)
    if rc != 0 and STACK == "kwrt":
        job["rc"] = rc
        job["status"] = "failed"
        job["detail"] = "编译失败"
        _save_job(job)
        return
    if rc != 0:
        # rootfs 分区装不下：装备层看到 ext4_allocate / out of space，把分区翻倍再试一次
        try:
            tail = open(log_path, encoding="utf-8", errors="replace").read()[-4000:]
        except OSError:
            tail = ""
        if "ext4_allocate" in tail or "out of space" in tail:
            bigger = __ensure_rootfs_size(max(cur * 2, ROOTFS_MIN_MB * 2))
            rf = os.path.join(
                IB_DIR,
                "build_dir/target-arm_cortex-a5+vfpv4_musl_eabi/linux-amlogic_meson8b/root.ext4")
            if os.path.exists(rf):
                os.remove(rf)
            _append_job_log(log_path, "\n[rootfs] %dM 装不下，改成 %dM 重试\n\n" % (cur, bigger), append=True)
            rc = __make_image(cmd, log_path, env, append=True)
    job["rc"] = rc
    job["seconds"] = round(time.time() - t0, 1)
    job["finished"] = _now()
    job["finished_ts"] = int(time.time())
    if rc != 0:
        job["status"] = "failed"
        job["detail"] = "编译失败"
        _save_job(job)
        return
    if STACK != "kwrt":
        __rootfs_fix(job)

    src = os.path.join(IB_DIR, "bin/targets/amlogic/meson8b")
    dest = os.path.join(OUT_DIR, job["id"])
    os.makedirs(dest, exist_ok=True)
    files = []
    img = None
    for name in sorted(os.listdir(src)):
        if (name.startswith("openwrt-") or name.startswith("kwrt-")) \
                and (name.endswith(".img.gz") or name.endswith(".manifest")):
            shutil.copy2(os.path.join(src, name), os.path.join(dest, name))
            if name.endswith(".img.gz"):
                img = os.path.join(dest, name)
            else:
                files.append({"name": name, "size": os.path.getsize(os.path.join(dest, name))})
                # 在清单末尾记一行用的是哪套模板 + 哪几项定制，日后排障对得上（不写密码明文）
                c = job.get("custom") or {}
                with open(os.path.join(dest, name), "a", encoding="utf-8") as mfh:
                    mfh.write("\ntemplate: %s\nlan_ip: %s\nwifi_ssid: %s\nroot_password: %s\n"
                              % (job.get("template_name", "?"), c.get("lan_ip", "-"),
                                 c.get("wifi_ssid") or "-",
                                 "已设置(未记录)" if c.get("root_password") else "-"))

    if img is None:
        job["status"] = "failed"
        job["error"] = "ImageBuilder 没出 img.gz"
        _save_job(job)
        return

    job["stage"] = "打包烧录包"
    job["detail"] = "打包烧录包"
    _save_job(job)
    cmd = [sys.executable, BURN_SCRIPT, "--img", img, "--outdir", dest,
           "--template", job["template"]]
    if job.get("rootfs_override"):
        cmd += ["--rootfs", job["rootfs_override"]]
    _append_job_log(log_path, "\n$ %s\n" % " ".join(cmd), append=True)
    rc = _run_logged(cmd, log_path, cwd=DATA_DIR)
    if rc != 0:
        job["status"] = "failed"
        job["error"] = "烧录包打包/校验失败（裸盘镜像留在 out 里，但没生成可下载的烧录包）"
        job["detail"] = "打包失败"
        _save_job(job)
        return
    info = None
    with open(log_path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if line.startswith("OK "):
                info = json.loads(line[3:])
    if not info:
        job["status"] = "failed"
        job["error"] = "打包脚本没报结果"
        job["detail"] = "打包失败"
        _save_job(job)
        return
    os.remove(img)  # 裸盘镜像用户用不上，别占 30MB
    files.insert(0, {"name": info["file"], "size": info["size"], "sha256": info["sha256"]})
    job["files"] = files
    job["status"] = "done"
    job["detail"] = "完成"
    job["finished"] = _now()
    job["finished_ts"] = int(time.time())
    _save_job(job)


def _worker():
    while True:
        job = None
        with _lock:
            if _queue:
                job = _queue.pop(0)
        if job is None:
            time.sleep(0.5)
            continue
        try:
            reclaim()           # 每次构建开始前回收旧包，失败目录整删
            _run_job(job)
        except Exception as exc:  # noqa: BLE001
            job["status"] = "failed"
            job["detail"] = "异常"
            job["error"] = str(exc)
            job["finished"] = _now()
            job["finished_ts"] = int(time.time())
            _save_job(job)


def ensure_worker():
    global _worker_started
    with _lock:
        if not _worker_started:
            threading.Thread(target=_worker, daemon=True).start()
            _worker_started = True


PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>玩客云固件构建站</title>
<style>
:root{--fg:#1c1f23;--mut:#6b7280;--line:#e5e7eb;--acc:#1668dc;--bg:#fff}
*{box-sizing:border-box}
body{margin:0;font:15px/1.65 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;color:var(--fg);background:#f7f8fa}
header{background:var(--bg);border-bottom:1px solid var(--line);padding:16px 24px}
.hd{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
h1{margin:0;font-size:19px;font-weight:650;display:flex;gap:9px;align-items:baseline;flex-wrap:wrap}
.verwrap{position:relative;display:inline-block}
.ver{font:500 12px/1 ui-monospace,Consolas,monospace;color:#1668dc;background:#eff5ff;border:1px solid #c7dbfb;border-radius:99px;padding:4px 9px;cursor:pointer;letter-spacing:.2px}
.ver:hover,.ver:focus-visible{background:#e3efff;border-color:#9fc4f8;outline:none}
.verpop{display:none;position:absolute;left:0;top:calc(100% + 8px);z-index:30;width:min(420px,82vw);background:#fff;color:var(--fg);border:1px solid var(--line);border-radius:10px;box-shadow:0 12px 32px rgba(15,23,42,.16);padding:12px 14px;text-align:left;font:13px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;cursor:default}
.verwrap:hover .verpop,.verwrap:focus-within .verpop{display:block}
.verpop .vt{font-weight:650;margin-bottom:4px;display:block}
.verpop ul{margin:4px 0 0;padding-left:18px}
.verpop li{margin:2px 0}
.verpop .vh{color:var(--mut);font-size:12px;margin-top:6px}
.hd .links{display:flex;gap:14px;align-items:center;flex-wrap:wrap}
.hd .links a{color:#6b7280;font-size:13.5px;text-decoration:none}
.hd .links a:hover{color:var(--acc)}
.hd .who{color:var(--fg);font-size:13.5px;border-left:1px solid var(--line);padding-left:12px}
.tools-link{font-size:12.5px;color:#6b7280;text-decoration:none;border-left:1px solid var(--line);padding-left:12px;margin-left:2px;white-space:nowrap}
.tools-link:hover{color:var(--acc)}
header p{margin:6px 0 0;color:var(--mut);font-size:13px}
main{max-width:980px;margin:22px auto 60px;padding:0 20px}
.card{background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:18px 20px;margin-bottom:16px}
.card h2{margin:0 0 4px;font-size:15px;font-weight:650;display:flex;gap:8px;align-items:center}
.card h2 .tag{font-size:11px;font-weight:500;color:var(--mut);border:1px solid var(--line);border-radius:6px;padding:1px 6px}
.hint{color:var(--mut);font-size:13px;margin:0 0 12px}
.selectcard{padding:16px 18px}
.selhead{display:flex;gap:12px;align-items:flex-start;justify-content:space-between;flex-wrap:wrap;margin-bottom:12px}
.selhead h2{margin:0 0 2px}
.selhead .hint{margin:0}
.modesw{display:inline-flex;background:#f3f4f6;border:1px solid var(--line);border-radius:9px;padding:3px;gap:2px;flex:0 0 auto}
.modebtn{background:transparent;color:#4b5563;border:0;border-radius:6px;padding:6px 11px;font-size:13px;line-height:1.25;display:inline-flex;gap:5px;align-items:center;cursor:pointer;font-weight:500}
.modebtn:hover{color:#1f2937}
.modebtn.active{background:#fff;color:#1668dc;box-shadow:0 1px 3px rgba(15,23,42,.12);font-weight:600}
.cnt{display:none;font:600 11px/1 ui-monospace,Consolas,monospace;color:#1668dc;background:#e3efff;border-radius:99px;padding:2px 5px;min-width:16px;text-align:center}
.cnt.on{display:inline-block}
.modebtn.active .cnt{background:#dbeafe}
.presetline{display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:10px 0 12px;border-top:1px solid var(--line)}
.presetlabel{font-size:12.5px;color:var(--mut);flex:0 0 auto}
.preset-row{display:flex;flex-wrap:wrap;gap:6px}
.preset-row .btn2{padding:5px 10px;font-size:12.5px;border-radius:7px}
.preset-row .btn2.on{border-color:#7aa7ee;background:#eff5ff;color:#1451a8;font-weight:600}
.selfilter{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin:0 0 10px;font-size:12.5px;color:var(--mut)}
.selchips{display:flex;gap:5px;flex-wrap:wrap}
.selchip{cursor:pointer;border:1px solid #c7dbfb;background:#eff5ff;color:#1451a8;border-radius:99px;padding:2px 8px;font-size:12px;font-family:inherit;line-height:1.5}
.selchip:hover{background:#e3efff;border-color:#9fc4f8}
.catwrap{overflow-x:auto;margin:0 -2px 12px;padding:2px;scrollbar-width:thin}
.cattabs{display:flex;gap:6px;flex-wrap:nowrap;min-width:max-content}
.cattab{background:#fff;color:#4b5563;border:1px solid var(--line);border-radius:999px;padding:5px 10px;font-size:12.5px;line-height:1.3;cursor:pointer;white-space:nowrap;display:inline-flex;gap:4px;align-items:center;font-weight:500}
.cattab:hover{border-color:#c7d2fe;background:#fafbff}
.cattab.active{background:#eff5ff;border-color:#9fc4f8;color:#1451a8;font-weight:600}
.grphead{display:flex;gap:8px;align-items:baseline;flex-wrap:wrap;margin:0 0 9px}
.grphead b{font-size:13.5px}
.grphead .ghint{color:var(--mut);font-size:12px}
.grphead .tag{font-size:11px;font-weight:500;color:var(--mut);border:1px solid var(--line);border-radius:6px;padding:1px 6px}
.opts{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
.opt{display:flex;gap:8px;align-items:flex-start;padding:10px 11px;border:1px solid var(--line);border-radius:9px;background:#fff;cursor:pointer;transition:border-color .15s,background .15s,box-shadow .15s}
.opt:hover{border-color:#b9cdf3;background:#fafbff}
.opt.on{border-color:#7aa7ee;background:#f2f7ff;box-shadow:inset 0 0 0 1px rgba(22,104,220,.18)}
.opt.dead{background:#fbfbfc;cursor:not-allowed;opacity:.72}
.opt input{margin:2px 0 0;flex:0 0 auto;accent-color:var(--acc)}
.optbody{min-width:0}
.opt .t{display:block;font-weight:600;font-size:13.5px;line-height:1.4}
.opt .d{display:block;color:var(--mut);font-size:12px;line-height:1.5;margin-top:2px}
.opt .miss{color:#b45309;font-size:12px;display:block;margin-top:2px}
@media(max-width:820px){.opts{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:540px){.opts{grid-template-columns:1fr}.selhead{align-items:stretch}.modesw{align-self:flex-start}}
.warn{border-color:#fcd34d;background:#fffbeb}
.base{font-family:ui-monospace,Consolas,monospace;font-size:12.5px;color:#374151;background:#f3f4f6;border-radius:8px;padding:12px;word-break:break-all}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px}
.fld label{display:block;font-size:12.5px;color:var(--mut);margin-bottom:4px}
.fld input{width:100%;padding:9px 10px;border:1px solid var(--line);border-radius:8px;font-size:14px;font-family:inherit}
.fld input:focus{outline:none;border-color:var(--acc);box-shadow:0 0 0 3px rgba(22,104,220,.12)}
.fld .e{color:#b91c1c;font-size:12px;margin-top:4px;display:none}
button{background:var(--acc);color:#fff;border:0;border-radius:8px;padding:11px 20px;font-size:15px;cursor:pointer}
button:disabled{background:#9ca3af;cursor:default}
pre{background:#0f172a;color:#d1e0ff;padding:14px;border-radius:8px;overflow:auto;max-height:420px;font-size:12.5px;line-height:1.5}
.mut{color:var(--mut);font-size:13px}
a{color:var(--acc)}
.chips{display:flex;flex-wrap:wrap;gap:6px}
.chip{font-family:ui-monospace,Consolas,monospace;font-size:12px;color:#374151;background:#f3f4f6;border:1px solid var(--line);border-radius:6px;padding:3px 7px}
.chip.miss{color:#b45309;border-color:#fcd34d;background:#fffbeb}
.btn2{background:#fff;color:var(--fg);border:1px solid var(--line);border-radius:8px;padding:10px 16px;font-size:14px;cursor:pointer}
.btn2:hover{border-color:#c7d2fe;background:#fafbff}
.btn2.mini{padding:4px 10px;font-size:12.5px}
details.fold>summary{cursor:pointer;font-size:17px;font-weight:700;list-style:none;outline:none}
details.fold>summary::-webkit-details-marker{display:none}
details.fold>summary:before{content:"▸";color:#6b7280;margin-right:6px;font-weight:400}
details.fold[open]>summary:before{content:"▾"}
details.fold>summary .mut{font-weight:400;font-size:13px}
details.fold.foldcard{padding:12px 18px}
details.fold.foldcard>summary{font-size:14px;font-weight:600;line-height:1.5;display:flex;gap:8px;align-items:center;flex-wrap:wrap}
details.fold.foldcard>summary:before{flex:0 0 auto}
details.fold.foldcard>summary .tag{font-size:11px;font-weight:500;color:var(--mut);border:1px solid var(--line);border-radius:6px;padding:1px 6px}
details.fold.foldcard[open]>summary{margin-bottom:10px}
#mask{position:fixed;inset:0;background:rgba(15,23,42,.45);z-index:50;display:none;align-items:center;justify-content:center;padding:20px}
#mask .box{background:#fff;border-radius:12px;max-width:560px;width:100%;padding:22px 24px;box-shadow:0 20px 60px rgba(0,0,0,.25);max-height:86vh;overflow:auto}
.expert-search{display:flex;gap:8px;margin:10px 0}
.expert-search input{flex:1;min-width:0;padding:9px 10px;border:1px solid var(--line);border-radius:8px;font-size:14px;font-family:inherit}
.expert-search input:focus{outline:none;border-color:var(--acc);box-shadow:0 0 0 3px rgba(22,104,220,.12)}
#expert_res{max-height:320px;overflow-y:auto;padding-right:2px}
.pkgresult{border:1px solid var(--line);border-radius:8px;padding:8px 10px;margin-bottom:6px;display:flex;gap:10px;align-items:flex-start;justify-content:space-between}
.pkgresult .pn{font-family:ui-monospace,Consolas,monospace;font-weight:650;font-size:13px;word-break:break-all}
.pkgresult .pd{color:var(--mut);font-size:12px;line-height:1.5}
.pkgresult .ps{color:var(--mut);font-size:11.5px;white-space:nowrap}
.chip.rm{cursor:pointer;display:inline-flex;gap:5px;align-items:center;font-family:inherit}
.chip.rm:hover{border-color:#fca5a5;background:#fef2f2;color:#b91c1c}
.depbox{margin-top:8px;background:#f8fafc;border:1px solid var(--line);border-radius:8px;padding:10px 12px;font-size:12.5px;color:#374151;line-height:1.65;word-break:break-word}
.chg{color:var(--fg);font-size:13.5px;line-height:1.7}
.chg h3{font-size:15px;margin:0 0 4px}
.chg ul{margin:6px 0 0;padding-left:20px}
.chg li{margin:3px 0}
.chg .meta{color:var(--mut);font-size:12px;margin-top:4px}
.chg .past{padding-top:10px;border-top:1px solid var(--line);margin-top:14px}
.bp-panel{background:linear-gradient(180deg,#fbfdff 0%,#f5f8ff 100%);border:1px solid #dbe6fb;border-radius:12px;padding:18px 18px 16px;margin-top:10px}
.bp-head{display:flex;justify-content:space-between;align-items:flex-end;margin-bottom:16px;gap:12px}
.bp-title{display:flex;align-items:center;gap:8px;font-size:20px;font-weight:700;color:#172033;margin-bottom:5px;line-height:1.3}
.bp-pulse{width:8px;height:8px;border-radius:50%;background:#2563eb;flex:0 0 auto}
.bp-pulse.active{box-shadow:0 0 0 0 rgba(37,99,235,.35);animation:bpPulse 1.7s infinite}
.bp-pulse.done{background:#059669}
.bp-pulse.failed{background:#dc2626}
.bp-pulse.queued{background:#94a3b8}
@keyframes bpPulse{70%{box-shadow:0 0 0 7px rgba(37,99,235,0)}100%{box-shadow:0 0 0 0 rgba(37,99,235,0)}}
.bp-sub{color:#6b7280;font-size:12.5px;line-height:1.5}
.bp-sub code{font:12px/1.4 ui-monospace,Consolas,monospace;color:#315fc4;word-break:break-all}
.bp-pctbox{text-align:right;flex:0 0 auto}
.bp-pctbox strong{display:block;font:700 31px/1 ui-monospace,Consolas,monospace;color:#1d4ed8;letter-spacing:-1px;font-variant-numeric:tabular-nums}
.bp-panel.is-done .bp-pctbox strong{color:#059669}
.bp-panel.is-failed .bp-pctbox strong{color:#dc2626}
.bp-panel.is-queued .bp-pctbox strong{color:#64748b}
.bp-pctbox span{display:block;color:#7a879c;font-size:11.5px;margin-top:5px}
.bp-steps{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:8px;margin-bottom:13px}
.bp-step{position:relative;border:1px solid #e2e8f2;border-radius:9px;padding:11px 10px 10px;background:#fff;min-height:78px;overflow:hidden}
.bp-step .bp-num{font:600 10px/1 ui-monospace,Consolas,monospace;color:#94a3b8;margin-bottom:9px}
.bp-step .bp-name{font-size:13px;font-weight:650;color:#64748b;line-height:1.35}
.bp-step .bp-state{font-size:11px;color:#94a3b8;margin-top:5px;line-height:1.35}
.bp-line{position:absolute;left:9px;right:9px;bottom:8px;height:3px;border-radius:99px;background:#e8eef7;overflow:hidden}
.bp-line i{display:block;height:100%;width:0;border-radius:99px;background:var(--c,#94a3b8);transition:width .4s ease}
.bp-step.bp-s0{--c:#22d3ee;--soft:#ecfbff;--bd:#bdeef4;--tx:#0e7490}
.bp-step.bp-s1{--c:#4f8cff;--soft:#eff5ff;--bd:#9fc4f8;--tx:#1d4ed8}
.bp-step.bp-s2{--c:#a78bfa;--soft:#f5f3ff;--bd:#ddd6fe;--tx:#6d28d9}
.bp-step.bp-s3{--c:#f5a524;--soft:#fffbeb;--bd:#fde68a;--tx:#b45309}
.bp-step.bp-s4{--c:#34d399;--soft:#ecfdf5;--bd:#a7f3d0;--tx:#047857}
.bp-step.done{border-color:var(--bd);background:linear-gradient(180deg,#fff,var(--soft))}
.bp-step.done .bp-num,.bp-step.done .bp-name,.bp-step.done .bp-state{color:var(--tx)}
.bp-step.active{border-color:var(--bd);background:#fff;box-shadow:0 4px 14px rgba(37,99,235,.12)}
.bp-step.active .bp-num,.bp-step.active .bp-name{color:var(--tx)}
.bp-step.active .bp-state{color:var(--tx);opacity:.82}
.bp-step.active .bp-line i{position:relative;overflow:hidden}
.bp-step.active .bp-line i:after{content:"";position:absolute;inset:0;background:linear-gradient(100deg,transparent 25%,rgba(255,255,255,.7) 50%,transparent 75%);animation:bpShine 1.6s linear infinite}
@keyframes bpShine{from{transform:translateX(-100%)}to{transform:translateX(100%)}}
.bp-step.failed{border-color:#fca5a5;background:#fef2f2}
.bp-step.failed .bp-num,.bp-step.failed .bp-name,.bp-step.failed .bp-state{color:#b91c1c}
.bp-step.failed .bp-line i{background:#ef4444}
.bp-totalbar{display:flex;gap:4px;height:9px;margin:2px 0 14px}
.bp-totalbar>div{flex-basis:0;min-width:20px;border-radius:99px;background:#e6edf7;overflow:hidden}
.bp-totalbar i{display:block;height:100%;width:0;border-radius:99px;transition:width .4s ease}
.bp-t1{flex-grow:8}.bp-t2{flex-grow:54}.bp-t3{flex-grow:12}.bp-t4{flex-grow:16}.bp-t5{flex-grow:10}
.bp-t1 i{background:#22d3ee}.bp-t2 i{background:#4f8cff}.bp-t3 i{background:#a78bfa}.bp-t4 i{background:#f5a524}.bp-t5 i{background:#34d399}
.bp-info{display:grid;grid-template-columns:1.45fr 1fr .7fr;gap:9px;margin-bottom:13px}
.bp-ibox{background:#fff;border:1px solid #e3ebf6;border-radius:9px;padding:9px 11px;min-width:0}
.bp-ibox label{display:block;color:#8491a5;font-size:10.5px;margin-bottom:3px}
.bp-ibox b{display:block;font-size:12.5px;color:#22314a;font-weight:650;line-height:1.45;word-break:break-all;font-variant-numeric:tabular-nums}
.bp-ibox b code{font:11.5px/1.35 ui-monospace,Consolas,monospace;color:#2b5ec9}
.bp-log{background:#0f172a;border-radius:9px;overflow:hidden;border:1px solid #1e2b45}
.bp-logtop{display:flex;justify-content:space-between;padding:7px 11px;background:#131e35;color:#92a5c6;font-size:11px;border-bottom:1px solid #1e2b45}
.bp-log pre{margin:0;padding:11px 12px;height:230px;max-height:230px;overflow:auto;border-radius:0;background:#0f172a;color:#c9d8ef;font:11.8px/1.65 ui-monospace,Consolas,monospace}
.bp-log[hidden],.bp-files[hidden]{display:none}
.bp-files{margin-top:14px;padding-top:14px;border-top:1px solid #e5e7eb}
@media(max-width:720px){.bp-steps{grid-template-columns:repeat(2,minmax(0,1fr))}.bp-info{grid-template-columns:1fr}.bp-head{align-items:flex-start}.bp-title{font-size:18px}.bp-pctbox strong{font-size:26px}}
@media(prefers-reduced-motion:reduce){.bp-pulse.active,.bp-step.active .bp-line i:after{animation:none}.bp-line i,.bp-totalbar i{transition:none}}
</style></head><body>
<header><div class="hd"><h1>玩客云固件构建站 <span class="verwrap"><button type="button" class="ver" id="verbtn" aria-haspopup="dialog" aria-label="查看版本改动"><span>__VER__</span></button><span class="verpop" id="verpop">__VER_POP__</span></span></h1>
__NAV____TOOLS_LINK__</div>
<p>只有一台设备：Thunder OneCloud / amlogic-meson8b。产物是 <b>*_burn.img.gz</b>，USB Burning Tool 直接导入就能烧，不用另外转换</p></header>
<main>
__NOTICE__
<form id="f">
__SELECT_CARD__
__CUSTOM__
__BASE_CARD__
<div class="card" id="buildCard">
  <h2>开始构建</h2>
  <p class="mut" id="tpl" style="margin:2px 0 14px">烧录模板：—</p>
  <p><button type="submit" id="go">开始构建</button>
  <button type="button" class="btn2" id="rst" style="margin-left:8px">恢复默认</button>
  <span class="mut" id="st" style="margin-left:12px"></span></p>
  <details class="fold" style="margin-top:18px">
    <summary>最终交给 ImageBuilder 的包 <span class="mut">（点开看完整清单，不看也不影响构建）</span></summary>
    <p class="hint" style="margin-top:10px">勾选变化会实时反映到这里。这一页的勾选和填写会自动记在浏览器里，下次打开还是这些。</p>
    <div class="base" id="pk">—</div>
  </details>
</div>
</form>
<div class="card" id="jobcard" style="display:none">
  <h2>构建 <span id="jid" class="tag"></span></h2>
  <div id="jbody"></div>
</div>
<div id="mask"><div class="box">
  <div id="mtitle" style="font-size:18px;font-weight:700;margin-bottom:10px"></div>
  <div id="mbody" class="mut" style="font-size:14px;line-height:1.7"></div>
  <p style="margin-top:18px;text-align:right"><button type="button" class="btn2" onclick="closeModal()">知道了</button></p>
</div></div>
__TOOLS_TPL__
</main>
<script>
const GROUPS = __GROUPS_JSON__;
const BASE = __BASE_JSON__;
const EXCL = __EXCL_JSON__;
const PRESETS = __PRESETS_JSON__;
const CHANGELOG = __CHANGELOG_JSON__;
const CUR_VER = __CUR_VER_JSON__;
const CUR_META = __CUR_META_JSON__;
const SHOW_VER_LABEL = __SHOW_VER_JSON__;
const ITEMS = {};
const ITEM_GROUP = {};
GROUPS.forEach(g => g.items.forEach(i => { ITEMS[i.id] = i; ITEM_GROUP[i.id] = g.id; }));
let EXPERT = [];
let ACTIVE_MODE = 'simple';
let ACTIVE_GROUP = '';
const LS_UI = 'meson8b.ui.v1';
function selected(){
  return [...document.querySelectorAll('input[name=item]:checked')].map(x=>x.value);
}
function pkgs(){
  const set = new Set(BASE);
  const sel = selected();
  GROUPS.forEach(g=>{
    const picked = g.items.filter(i=>sel.includes(i.id));
    const use = g.mode === 'single' ? picked.slice(0,1) : picked;
    use.forEach(i=>i.packages.forEach(p=>set.add(p)));
  });
  EXPERT.forEach(p=>set.add(p));
  return [...set].concat(EXCL.map(p=>'-'+p));
}
function saveUI(){
  try{ localStorage.setItem(LS_UI, JSON.stringify({mode:ACTIVE_MODE, group:ACTIVE_GROUP})); }catch(e){}
}
function loadUI(){
  try{ return JSON.parse(localStorage.getItem(LS_UI) || 'null') || {}; }catch(e){ return {}; }
}
function activateGroup(gid, persist){
  if(!GROUPS.some(g=>g.id===gid)) gid = GROUPS.length ? GROUPS[0].id : '';
  ACTIVE_GROUP = gid;
  document.querySelectorAll('.cattab').forEach(btn=>{
    const on = btn.dataset.group === gid;
    btn.classList.toggle('active', on);
    btn.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  document.querySelectorAll('.grp-panel').forEach(p=>{
    const on = p.dataset.group === gid;
    p.classList.toggle('active', on);
    p.hidden = !on;
  });
  if(persist) saveUI();
}
function setMode(mode, persist){
  ACTIVE_MODE = mode === 'expert' ? 'expert' : 'simple';
  const simple = document.getElementById('simplePanel');
  const expert = document.getElementById('expertPanel');
  if(simple) simple.hidden = ACTIVE_MODE !== 'simple';
  if(expert) expert.hidden = ACTIVE_MODE !== 'expert';
  document.querySelectorAll('.modebtn').forEach(btn=>{
    const on = btn.dataset.mode === ACTIVE_MODE;
    btn.classList.toggle('active', on);
    btn.setAttribute('aria-selected', on ? 'true' : 'false');
  });
  if(persist) saveUI();
}
function setCount(el, n){
  if(!el) return;
  el.textContent = String(n);
  el.classList.toggle('on', n > 0);
}
function renderSummary(selArr){
  const box = document.getElementById('selSummary');
  if(!box) return;
  if(!selArr.length){ box.style.display = 'none'; box.innerHTML = ''; return; }
  box.style.display = 'flex';
  box.innerHTML = '';
  const lab = document.createElement('span');
  lab.innerHTML = '已选功能 <b>' + selArr.length + '</b> 项：';
  box.appendChild(lab);
  const chips = document.createElement('div'); chips.className = 'selchips';
  selArr.forEach(id=>{
    const it = ITEMS[id]; if(!it) return;
    const b = document.createElement('button');
    b.type = 'button'; b.className = 'selchip'; b.textContent = it.name; b.title = '点击跳到所在分类';
    b.addEventListener('click', ()=>activateGroup(ITEM_GROUP[id], true));
    chips.appendChild(b);
  });
  box.appendChild(chips);
}
function syncPresetActive(selSet){
  document.querySelectorAll('[data-preset]').forEach(btn=>{
    const p = PRESETS.find(x=>x.id===btn.dataset.preset); if(!p) return;
    const want = new Set(p.items || []);
    let same = selSet.size === want.size;
    if(same) for(const id of want){ if(!selSet.has(id)){ same = false; break; } }
    btn.classList.toggle('on', same);
  });
}
function render(){
  document.getElementById('pk').textContent = pkgs().join(' ');
  const c = custom();
  const bits = [`主机名 ${c.brand||'OpenWrt'}-MAC后6位`, `后台 ${c.lan_ip}`];
  if(c.wifi_ssid) bits.push(`WiFi ${c.wifi_ssid}`);
  else bits.push('WiFi 自动命名');
  document.getElementById('tpl').textContent =
    `烧录模板：__TPL_NAME__（32MB 引导分区，内核不压缩）· ${bits.join('，')}`;
  const selArr = selected();
  const selSet = new Set(selArr);
  document.querySelectorAll('.opt').forEach(l=>{
    const inp = l.querySelector('input[name=item]');
    if(inp) l.classList.toggle('on', inp.checked);
  });
  GROUPS.forEach(g=>{
    const n = g.items.filter(i=>selSet.has(i.id)).length;
    setCount(document.querySelector('.cattab[data-group="' + g.id + '"] .cnt'), n);
  });
  renderSummary(selArr);
  setCount(document.getElementById('modeSimpleN'), selArr.length);
  setCount(document.getElementById('modeExpertN'), EXPERT.length);
  syncPresetActive(selSet);
}
function custom(){
  const g = id => (document.getElementById(id)||{}).value || '';
  return {brand:g('brand').trim(), lan_ip:g('lan_ip').trim(), root_password:g('root_password'),
          wifi_ssid:g('wifi_ssid').trim(), wifi_key:g('wifi_key')};
}
['brand','lan_ip','root_password','wifi_ssid','wifi_key'].forEach(id=>{
  const el=document.getElementById(id);
  if(el) el.addEventListener('input', render);
});
document.addEventListener('change', e=>{
  if(e.target.name!=='item') return;
  if(e.target.checked){
    const g = GROUPS.find(g=>g.items.some(i=>i.id===e.target.value));
    if(g && g.mode==='single'){
      g.items.forEach(i=>{ if(i.id!==e.target.value){
        const el=document.querySelector(`input[value="${i.id}"]`); if(el) el.checked=false; }});
    }
  }
  render();
  updateDeps();
});

// ---- 记忆：勾选与填写都存在浏览器本地，下次打开还是这些 ----
// 只存非敏感项；后台密码不落本地，永远是页面默认值（admin）。
const LS = 'meson8b.form.v1';
let saveT = null;
function snapshot(){
  const c = custom();
  return {v:1, items:selected(), extra_packages:EXPERT,
          custom:{brand:c.brand, lan_ip:c.lan_ip, wifi_ssid:c.wifi_ssid, wifi_key:c.wifi_key}};
}
function saveSoon(){
  clearTimeout(saveT);
  saveT = setTimeout(()=>{ try{ localStorage.setItem(LS, JSON.stringify(snapshot())); }catch(e){} }, 500);
}
function restoreForm(){
  let s = null;
  try{ s = JSON.parse(localStorage.getItem(LS) || 'null'); }catch(e){}
  if(!s) return;
  (s.items||[]).forEach(id=>{
    const el = document.querySelector(`input[name=item][value="${id}"]`);
    if(el && !el.disabled) el.checked = true;
  });
  if(Array.isArray(s.extra_packages)){
    EXPERT = s.extra_packages.filter(x=>typeof x==='string' && /^[A-Za-z0-9][A-Za-z0-9+._-]{0,127}$/.test(x));
  }
  const c = s.custom || {};
  ['brand','lan_ip','wifi_ssid','wifi_key'].forEach(k=>{
    if(c[k] === undefined) return;
    const el = document.getElementById(k);
    if(el) el.value = c[k];
  });
}
document.addEventListener('input', saveSoon);
document.addEventListener('change', saveSoon);
document.getElementById('rst').addEventListener('click', ()=>{
  try{ localStorage.removeItem(LS); localStorage.removeItem(LS_UI); }catch(e){}
  location.reload();
});
document.querySelectorAll('.cattab').forEach(btn=>{
  btn.addEventListener('click', ()=>activateGroup(btn.dataset.group, true));
});
document.querySelectorAll('.modebtn').forEach(btn=>{
  btn.addEventListener('click', ()=>setMode(btn.dataset.mode, true));
});

// ---- 一键方案 ----
document.querySelectorAll('[data-preset]').forEach(btn=>{
  btn.addEventListener('click', ()=>{
    const p = PRESETS.find(x=>x.id===btn.dataset.preset);
    if(!p) return;
    const want = new Set(p.items||[]);
    document.querySelectorAll('input[name=item]').forEach(el=>{
      if(!el.disabled) el.checked = want.has(el.value);
    });
    render(); updateDeps(); saveSoon();
  });
});

// ---- 专家模式：全量包搜索 + 依赖预览 ----
const xq = document.getElementById('expert_q');
const xres = document.getElementById('expert_res');
const xchips = document.getElementById('expert_chips');
const xcount = document.getElementById('expert_n');
const depBox = document.getElementById('expert_dep');
let xTimer = null, xSeq = 0, depSeq = 0, lastResults = [];
function fmtKb(kb){
  const n = Number(kb) || 0;
  if(!n) return '';
  if(n >= 1024*1024) return (n/1024/1024).toFixed(1)+' GB';
  if(n >= 1024) return (n/1024).toFixed(1)+' MB';
  return n+' KB';
}
function renderExpert(){
  xchips.innerHTML = '';
  if(!EXPERT.length){
    xchips.innerHTML = '<span class="mut" style="font-size:12.5px">还没有选择</span>';
  } else {
    EXPERT.forEach(p=>{
      const b = document.createElement('button');
      b.type = 'button'; b.className = 'chip rm'; b.title = '点击移除';
      b.textContent = p + ' ×';
      b.addEventListener('click', ()=>{
        EXPERT = EXPERT.filter(x=>x!==p);
        renderExpert(); render(); updateDeps(); saveSoon();
        if(lastResults.length) renderResults(lastResults);
      });
      xchips.appendChild(b);
    });
  }
  xcount.textContent = String(EXPERT.length);
  setCount(document.getElementById('modeExpertN'), EXPERT.length);
}
function renderResults(items){
  lastResults = items || [];
  xres.innerHTML = '';
  if(!lastResults.length){
    xres.innerHTML = '<p class="mut" style="font-size:12.5px;margin:6px 0">没找到，换个英文关键词（例如 aria2 / wireguard / printer）试试。</p>';
    return;
  }
  lastResults.forEach(it=>{
    const row = document.createElement('div'); row.className = 'pkgresult';
    const left = document.createElement('div');
    const pn = document.createElement('div'); pn.className = 'pn'; pn.textContent = it.name;
    const pd = document.createElement('div'); pd.className = 'pd'; pd.textContent = it.desc || '';
    left.appendChild(pn); left.appendChild(pd); row.appendChild(left);
    const right = document.createElement('div');
    right.style.cssText = 'display:flex;gap:8px;align-items:center;flex:0 0 auto';
    if(it.size){
      const sz = document.createElement('span'); sz.className = 'ps'; sz.textContent = fmtKb(it.size);
      right.appendChild(sz);
    }
    const add = document.createElement('button');
    add.type = 'button'; add.className = 'btn2 mini';
    if(EXPERT.includes(it.name)){
      add.textContent = '已选'; add.disabled = true;
    } else {
      add.textContent = '+ 选取';
      add.addEventListener('click', ()=>{
        if(!EXPERT.includes(it.name)) EXPERT.push(it.name);
        renderExpert(); render(); updateDeps(); saveSoon(); renderResults(lastResults);
      });
    }
    right.appendChild(add); row.appendChild(right); xres.appendChild(row);
  });
}
async function doSearch(){
  const q = (xq.value || '').trim();
  if(q.length < 2){
    xres.innerHTML = '<p class="mut" style="font-size:12.5px;margin:6px 0">至少输入 2 个字符再搜索。</p>';
    lastResults = [];
    return;
  }
  xres.innerHTML = '<p class="mut" style="font-size:12.5px;margin:6px 0">搜索中…</p>';
  const seq = ++xSeq;
  try{
    const r = await fetch('/api/packages/search?q=' + encodeURIComponent(q));
    const j = await r.json();
    if(seq !== xSeq) return;
    if(!r.ok){ xres.innerHTML = '<p class="mut" style="font-size:12.5px;margin:6px 0">' + esc(j.error || '搜索失败') + '</p>'; return; }
    renderResults(j.items || []);
  }catch(e){
    if(seq === xSeq) xres.innerHTML = '<p class="mut" style="font-size:12.5px;margin:6px 0">搜索失败，请稍后再试。</p>';
  }
}
async function updateDeps(){
  if(!EXPERT.length){
    depBox.style.display = 'none'; depBox.innerHTML = '';
    return;
  }
  const seq = ++depSeq;
  depBox.style.display = 'block';
  depBox.innerHTML = '<span class="mut">正在计算依赖…</span>';
  try{
    const existing = pkgs().filter(p=>!p.startsWith('-'));
    const r = await fetch('/api/packages/deps', {method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({packages:EXPERT, existing})});
    const j = await r.json();
    if(seq !== depSeq) return;
    if(!r.ok){ depBox.textContent = j.error || '依赖预览失败'; return; }
    depBox.innerHTML = '';
    const names = j.resolved || [];
    const line1 = document.createElement('div');
    if(!names.length && !(j.missing||[]).length){
      line1.textContent = '这些包已经在底座或已勾选套餐里，不会重复添加。';
    } else {
      line1.innerHTML = `将新增 <b>${names.length}</b> 个包${j.total_kb?`，预计占用约 <b>${esc(fmtKb(j.total_kb))}</b>`:''}（含自动补的依赖）：`;
      depBox.appendChild(line1);
      if(names.length){
        const chips = document.createElement('div'); chips.className = 'chips'; chips.style.marginTop = '6px';
        names.forEach(n=>{ const s = document.createElement('span'); s.className = 'chip'; s.textContent = n; chips.appendChild(s); });
        depBox.appendChild(chips);
      }
    }
    if((j.extra||[]).length){
      const e = document.createElement('div'); e.style.marginTop = '6px';
      e.textContent = '其中自动补装的依赖：' + j.extra.join('、');
      depBox.appendChild(e);
    }
    if((j.missing||[]).length){
      const m = document.createElement('div'); m.style.cssText = 'margin-top:6px;color:#b45309';
      m.textContent = '索引里暂时没解析到的依赖/包名：' + j.missing.join('、') + '（仅预览提示，最终以 ImageBuilder 为准）';
      depBox.appendChild(m);
    }
  }catch(e){
    if(seq === depSeq) depBox.textContent = '依赖预览失败，请稍后再试。';
  }
}
if(xq){
  xq.addEventListener('input', ()=>{ clearTimeout(xTimer); xTimer = setTimeout(doSearch, 280); });
  xq.addEventListener('keydown', e=>{
    if(e.key === 'Enter'){ e.preventDefault(); clearTimeout(xTimer); doSearch(); }
  });
  document.getElementById('expert_go').addEventListener('click', ()=>{ clearTimeout(xTimer); doSearch(); });
}

// ---- 版本号：悬停看摘要，点击看本版与历史完整改动 ----
function chgHtml(e, isCur){
  let h = '<div class="chg"><h3>v' + esc(e.version) + (e.title ? ' · ' + esc(e.title) : '') + '</h3>';
  const meta = [];
  if(e.date) meta.push(esc(e.date));
  if(isCur && CUR_META.commit) meta.push('commit ' + esc(CUR_META.commit));
  if(isCur && CUR_META.time) meta.push('构建于 ' + esc(CUR_META.time));
  if(meta.length) h += '<div class="meta">' + meta.join(' · ') + '</div>';
  const cs = e.changes || [];
  if(cs.length) h += '<ul>' + cs.map(x=>'<li>' + esc(x) + '</li>').join('') + '</ul>';
  return h + '</div>';
}
function showChangelog(){
  const cur = CHANGELOG.find(e=>String(e.version) === String(CUR_VER));
  let h = '';
  if(cur){
    h += chgHtml(cur, true);
  } else {
    h += '<div class="chg"><h3>' + esc(SHOW_VER_LABEL) + '</h3><p>这一版还没有登记改动记录。</p>';
    const meta = [];
    if(CUR_META.commit) meta.push('commit ' + esc(CUR_META.commit));
    if(CUR_META.time) meta.push('构建于 ' + esc(CUR_META.time));
    if(meta.length) h += '<div class="meta">' + meta.join(' · ') + '</div>';
    h += '</div>';
  }
  const past = CHANGELOG.filter(e=>String(e.version) !== String(CUR_VER));
  if(past.length){
    h += '<div class="chg past"><h3 style="margin-bottom:2px">历史版本</h3>';
    past.forEach(e=>{ h += '<div style="margin-top:10px">' + chgHtml(e, false) + '</div>'; });
    h += '</div>';
  }
  openModal('版本改动 · ' + SHOW_VER_LABEL, h);
}
const verbtn = document.getElementById('verbtn');
if(verbtn) verbtn.addEventListener('click', showChangelog);
const toolsLink = document.getElementById('toolsLink');
if(toolsLink) toolsLink.addEventListener('click', e=>{
  e.preventDefault();
  const tpl = document.getElementById('toolsTpl');
  if(tpl) openModal('刷机工具', tpl.innerHTML);
});

restoreForm();
renderExpert();
const initUI = loadUI();
const initSel = selected();
let initGroup = (initUI.group && GROUPS.some(g=>g.id===initUI.group)) ? initUI.group : '';
if(!initGroup){
  const withSel = GROUPS.find(g=>g.items.some(i=>initSel.includes(i.id)));
  initGroup = withSel ? withSel.id : ((GROUPS[0] && GROUPS[0].id) || '');
}
setMode(initUI.mode === 'expert' ? 'expert' : 'simple', false);
activateGroup(initGroup, false);
render();
if(EXPERT.length) updateDeps();
let timer=null, jid=null, bpView=null, pollTimer=null, pollInFlight=false;
document.getElementById('f').addEventListener('submit', async ev=>{
  ev.preventDefault();
  const btn=document.getElementById('go'); btn.disabled=true;
  document.getElementById('st').textContent='提交中…';
  const r = await fetch('/api/build',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({items:selected(), extra_packages:EXPERT, custom:custom()})});
  const j = await r.json();
  if(!r.ok){ document.getElementById('st').textContent=j.error||'失败'; btn.disabled=false; return; }
  stopPolling(); jid=j.id; bpView=null;
  document.getElementById('jobcard').style.display='block';
  document.getElementById('jid').textContent=jid;
  document.getElementById('jbody').innerHTML='';
  document.getElementById('st').textContent='已排队，位置 '+j.queue_pos;
  poll();
});
function bpFallback(){
  return {state:'active',pct:0,stage_index:0,stage_name:'编译中',detail:'正在准备构建',packages_done:0,substage:'',
    stages:['准备构建','安装软件包','收尾 rootfs','生成磁盘镜像','打包并校验'].map((name,i)=>({name,state:i===0?'active':'pending',fill:0}))};
}
function bpProgress(j, st){
  let p = j.progress;
  if(!p){
    p = bpFallback();
    if(st==='done'){
      p.pct=100; p.stage_index=4; p.stage_name='完成'; p.detail='5 个阶段全部完成';
      p.stages.forEach(s=>{ s.state='done'; s.fill=1; });
    } else if(st==='queued'){
      p.pct=0; p.stage_index=0; p.stage_name='排队中'; p.detail='等待前一个构建完成';
      p.stages.forEach(s=>{ s.state='pending'; s.fill=0; });
    } else if(st==='failed'){
      p.stages[0].state='failed';
      p.detail = j.error || j.detail || '构建失败';
    }
  }
  return p;
}
function bpShellHtml(){
  return `<div class="bp-panel" id="bpPanel">
    <div class="bp-head">
      <div><div class="bp-title"><span class="bp-pulse" id="bpPulse"></span><span id="bpTitle"></span></div><div class="bp-sub" id="bpSub"></div></div>
      <div class="bp-pctbox"><strong id="bpPct">0%</strong><span id="bpElapsedTop">已用 —s</span></div>
    </div>
    <div class="bp-steps" id="bpSteps"></div>
    <div class="bp-totalbar" id="bpBar"></div>
    <div class="bp-info">
      <div class="bp-ibox"><label>当前处理</label><b id="bpCur"></b></div>
      <div class="bp-ibox"><label>阶段进度</label><b id="bpMid"></b></div>
      <div class="bp-ibox"><label>构建用时</label><b id="bpElapsedBox">— 秒</b></div>
    </div>
    <div class="bp-log" id="bpLog" hidden><div class="bp-logtop"><span>实时日志</span><span id="bpLogHint">自动滚动</span></div><pre id="bpLogPre"></pre></div>
    <div class="bp-files" id="bpFiles" hidden></div>
  </div>`;
}
function bpEnsureView(p){
  if(bpView && bpView.jid===jid) return bpView;
  const host=document.getElementById('jbody');
  host.innerHTML=bpShellHtml();
  const mk=id=>document.getElementById(id);
  const names=(p.stages && p.stages.length) ? p.stages : bpFallback().stages;
  const stepsWrap=mk('bpSteps');
  const steps=[];
  for(let i=0;i<5;i++){
    const el=document.createElement('div');
    el.className='bp-step bp-s'+i;
    const num=document.createElement('div'); num.className='bp-num'; num.textContent='0'+(i+1);
    const name=document.createElement('div'); name.className='bp-name'; name.textContent=(names[i] && names[i].name) || '';
    const st=document.createElement('div'); st.className='bp-state';
    const line=document.createElement('div'); line.className='bp-line';
    const fill=document.createElement('i');
    line.appendChild(fill);
    el.appendChild(num); el.appendChild(name); el.appendChild(st); el.appendChild(line);
    stepsWrap.appendChild(el);
    steps.push({root:el,name:name,state:st,fill:fill});
  }
  const barWrap=mk('bpBar');
  const bars=[];
  for(let i=0;i<5;i++){
    const d=document.createElement('div'); d.className='bp-t'+(i+1);
    const fill=document.createElement('i'); d.appendChild(fill); barWrap.appendChild(d); bars.push(fill);
  }
  const pre=mk('bpLogPre');
  const logHint=mk('bpLogHint');
  const view={jid:jid, refs:{
      panel:mk('bpPanel'), pulse:mk('bpPulse'), title:mk('bpTitle'), sub:mk('bpSub'),
      pct:mk('bpPct'), elapsedTop:mk('bpElapsedTop'), elapsedBox:mk('bpElapsedBox'),
      cur:mk('bpCur'), mid:mk('bpMid'), log:mk('bpLog'), logHint:logHint, pre:pre, files:mk('bpFiles')
    }, steps:steps, bars:bars,
    tail:'', baseElapsed:null, basePerf:0, ticking:false, fixedElapsed:null, lastStatus:'', filesRendered:false};
  pre.addEventListener('scroll', ()=>{
    if(bpView !== view) return;
    const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 24;
    logHint.textContent = atBottom ? '自动滚动' : '已暂停自动滚动';
  });
  bpView=view;
  return view;
}
function bpPaintElapsed(view, st){
  let txt;
  if(st==='active' && view.ticking){
    const base=(view.baseElapsed==null ? 0 : view.baseElapsed);
    const val=Math.max(0, base + (performance.now() - view.basePerf) / 1000);
    txt=val.toFixed(1);
    view.lastLiveElapsed=val;
  } else if((st==='done' || st==='failed') && view.fixedElapsed!=null){
    txt=String(view.fixedElapsed);
  } else {
    txt='—';
  }
  const label = st==='done' ? '用时' : '已用';
  const topStr=label + ' ' + txt + (txt==='—' ? '' : 's');
  const boxStr=txt + ' 秒';
  if(view.refs.elapsedTop.textContent !== topStr) view.refs.elapsedTop.textContent = topStr;
  if(view.refs.elapsedBox.textContent !== boxStr) view.refs.elapsedBox.textContent = boxStr;
}
function bpFileLinksHtml(files){
  return (files||[]).map(f=>{
    const href='/out/'+encodeURIComponent(jid)+'/'+encodeURIComponent(f.name);
    const sha=f.sha256?`<br><span class="mut" style="font-family:ui-monospace,monospace;font-size:11.5px">sha256 ${esc(f.sha256)}</span>`:'';
    return `<p><a href="${href}">${esc(f.name)}</a> <span class="mut">${(f.size/1048576).toFixed(1)} MB</span>${sha}</p>`;
  }).join('');
}
function bpRenderFiles(j){
  const box=bpView.refs.files;
  box.textContent='';
  (j.files||[]).forEach(f=>{
    const p=document.createElement('p');
    const a=document.createElement('a');
    a.href='/out/'+encodeURIComponent(jid)+'/'+encodeURIComponent(f.name);
    a.textContent=f.name;
    p.appendChild(a);
    p.appendChild(document.createTextNode(' '));
    const size=document.createElement('span'); size.className='mut';
    size.textContent=(f.size/1048576).toFixed(1)+' MB';
    p.appendChild(size);
    if(f.sha256){
      p.appendChild(document.createElement('br'));
      const sh=document.createElement('span'); sh.className='mut';
      sh.style.cssText='font-family:ui-monospace,monospace;font-size:11.5px';
      sh.textContent='sha256 '+f.sha256;
      p.appendChild(sh);
    }
    box.appendChild(p);
  });
  const note=document.createElement('p'); note.className='mut'; note.style.marginBottom='0';
  note.appendChild(document.createTextNode('刷机：拆机短接进 USB Burning Tool，选这个 '));
  const code=document.createElement('code'); code.textContent='*_burn.img.gz'; note.appendChild(code);
  note.appendChild(document.createTextNode(' 烧 eMMC；刷之前先备份原机 eMMC。'));
  box.appendChild(note);
}
function bpUpdate(j, st, withLog){
  const p=bpProgress(j, st);
  const stages=p.stages || [];
  const view=bpEnsureView(p);
  const refs=view.refs;
  const total=stages.length || 5;
  const idx=Math.max(0, Math.min(total-1, p.stage_index || 0));
  const pct=st==='done' ? 100 : Math.max(0, Math.min(99, Math.round(p.pct || 0)));
  const title=st==='done' ? '构建完成' : st==='failed' ? `构建失败 · ${p.stage_name || ''}` : st==='queued' ? '排队中' : `正在${p.stage_name || '构建'}`;
  let sub='';
  if(st==='done') sub='5 个阶段全部完成 · 共 ' + (j.seconds == null ? '—' : j.seconds) + ' 秒';
  else if(st==='failed') sub=`第 ${idx+1} / ${total} 阶段失败` + (j.rc!=null?` · rc=${j.rc}`:'');
  else if(st==='queued') sub='等待前一个构建完成';
  else sub=`第 ${idx+1} / ${total} 阶段 · ${p.detail || '正在构建'} · 首次装包约 2–4 分钟`;
  let mid=`第 ${idx+1} / ${total} 阶段`;
  if(st==='done') mid='全部 5 个阶段完成';
  else if(st==='failed') mid=`停在「${p.stage_name || '构建'}」阶段`;
  else if(idx===1 && p.packages_done) mid=`已处理 ${p.packages_done} 个包`;
  else if(idx===4 && p.substage) mid=p.substage;
  let cur=p.detail || (st==='done' ? '镜像与烧录包已生成' : st==='queued' ? '等待前一个构建完成' : '正在准备构建');
  if(st==='failed') cur=j.error || p.detail || j.detail || '构建失败';

  refs.panel.className='bp-panel is-'+st;
  refs.pulse.className='bp-pulse '+st;
  refs.title.textContent=title;
  refs.sub.textContent=sub;
  refs.pct.textContent=pct+'%';
  refs.cur.textContent=cur;
  refs.mid.textContent=mid;
  const fallbackNames=bpFallback().stages;
  for(let i=0;i<5;i++){
    const s=stages[i] || {name:fallbackNames[i].name,state:'pending',fill:0};
    const step=view.steps[i];
    if(step){
      step.root.className='bp-step bp-s'+i+' '+(s.state||'pending');
      step.name.textContent=s.name || fallbackNames[i].name;
      const tx=s.state==='done' ? '✓ 已完成' : s.state==='failed' ? '失败' : s.state==='active' ? ((i===1 && p.packages_done) ? `进行中 · ${p.packages_done} 个包` : '进行中') : '等待';
      step.state.textContent=tx;
      const fill=Math.max(0,Math.min(100,Math.round((s.fill||0)*100)));
      step.fill.style.width=fill+'%';
      if(view.bars[i]) view.bars[i].style.width=fill+'%';
    }
  }

  view.lastStatus=st;
  if(st==='done'){
    view.ticking=false;
    view.fixedElapsed=(j.seconds==null ? null : Number(j.seconds));
    bpPaintElapsed(view, st);
  } else if(st==='failed'){
    view.ticking=false;
    if(j.elapsed!=null) view.fixedElapsed=Number(j.elapsed);
    else if(view.lastLiveElapsed!=null) view.fixedElapsed=view.lastLiveElapsed.toFixed(1);
    bpPaintElapsed(view, st);
  } else if(st==='queued'){
    view.ticking=false; view.fixedElapsed=null;
    bpPaintElapsed(view, st);
  } else {
    const now=performance.now();
    if(j.elapsed!=null){
      const nextBase=Number(j.elapsed);
      const localNow=(view.baseElapsed==null ? 0 : view.baseElapsed + (now - view.basePerf) / 1000);
      if(view.baseElapsed==null || nextBase >= localNow - 0.05){
        view.baseElapsed=nextBase;
        view.basePerf=now;
      }
    } else if(view.baseElapsed==null){
      view.baseElapsed=0;
      view.basePerf=now;
    }
    view.ticking=true; view.fixedElapsed=null;
    bpPaintElapsed(view, 'active');
  }

  if(withLog && j.tail){
    refs.log.hidden=false;
    if(view.tail !== j.tail){
      const pre=refs.pre;
      const stick=!view.tail || (pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 24);
      const prevTop=pre.scrollTop, prevLeft=pre.scrollLeft;
      pre.textContent=j.tail;
      if(stick){
        pre.scrollTop=pre.scrollHeight;
        refs.logHint.textContent='自动滚动';
      } else {
        pre.scrollTop=prevTop;
        pre.scrollLeft=prevLeft;
        refs.logHint.textContent='已暂停自动滚动';
      }
      view.tail=j.tail;
    }
  } else {
    refs.log.hidden=true;
  }

  if(st==='done'){
    refs.files.hidden=false;
    if(!view.filesRendered){ bpRenderFiles(j); view.filesRendered=true; }
  } else {
    refs.files.hidden=true;
  }
  return view;
}
setInterval(()=>{
  if(bpView && bpView.lastStatus==='active' && bpView.ticking) bpPaintElapsed(bpView, 'active');
}, 100);
function stopPolling(){ clearTimeout(pollTimer); pollTimer=null; }
function schedulePoll(ms){
  clearTimeout(pollTimer); pollTimer=null;
  if(document.hidden) return;
  pollTimer=setTimeout(poll, ms);
}
document.addEventListener('visibilitychange', ()=>{
  if(document.hidden){ stopPolling(); return; }
  if(jid && (!bpView || bpView.lastStatus==='active' || bpView.lastStatus==='queued')){
    clearTimeout(pollTimer); pollTimer=null; poll();
  }
});
async function poll(){
  if(!jid) return;
  if(pollInFlight) return;
  pollInFlight=true;
  const myJid=jid;
  let j=null, failedFetch=false;
  try{
    const r=await fetch('/api/job/'+encodeURIComponent(myJid));
    if(!r.ok) throw new Error('HTTP '+r.status);
    j=await r.json();
  }catch(e){ failedFetch=true; }
  pollInFlight=false;
  if(jid!==myJid) return;
  if(failedFetch || !j){ schedulePoll(2500); return; }
  if(j.status==='queued'){
    bpUpdate(j,'queued',false);
    schedulePoll(2500);
  } else if(j.status==='running'){
    bpUpdate(j,'active',true);
    const stageIdx=(j.progress && j.progress.stage_index) || 0;
    schedulePoll(stageIdx>=4 ? 1000 : 2500);
  } else if(j.status==='done'){
    bpUpdate(j,'done',false);
    const links=bpFileLinksHtml(j.files);
    document.getElementById('st').textContent='完成'; document.getElementById('go').disabled=false;
    openModal('✅ 构建完成', `<p>用时 ${esc(j.seconds)} 秒，镜像已经生成好了。</p>${links}<p class="mut" style="margin-top:12px">刷机：拆机短接进 USB Burning Tool，选 <code>*_burn.img.gz</code> 烧 eMMC。刷之前先备份原机 eMMC。</p>`);
    document.getElementById('jobcard').scrollIntoView({behavior:'smooth',block:'center'});
    stopPolling(); return;
  } else {
    bpUpdate(j,'failed',true);
    document.getElementById('st').textContent='失败'; document.getElementById('go').disabled=false;
    openModal('❌ 构建失败', `<p>${esc(j.error || ('返回码 rc=' + j.rc))}。日志留在页面下面的构建卡片里，复制最后几十行给我就能看。</p>`);
    stopPolling(); return;
  }
}
function openModal(title, html){
  document.getElementById('mtitle').textContent = title;
  document.getElementById('mbody').innerHTML = html;
  document.getElementById('mask').style.display = 'flex';
}
function closeModal(){ document.getElementById('mask').style.display = 'none'; }
document.addEventListener('keydown', e=>{ if(e.key==='Escape') closeModal(); });
function esc(s){ return String(s||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
</script></body></html>"""


def render_page(nav=""):
    group_html = []
    tab_html = []
    base_miss = [p for p in RECIPES["base_packages"]
                 if available_packages() and p not in available_packages()]
    notice = ""
    if base_miss:
        notice = ('<div class="card warn"><h2>包源缺底座包</h2>'
                  '<p class="hint">这些包不在 ImageBuilder 的 packages 目录里，'
                  '现在点构建必然失败：%s</p></div>' % html.escape(" ".join(base_miss)))
    for idx, g in enumerate(RECIPES["groups"]):
        rows = []
        for it in g["items"]:
            miss = missing_for(it["id"])
            tpl_miss = bool(it.get("template")) and not os.path.isfile(
                os.path.join(TEMPLATE_DIR, it["template"]))
            dead = bool(miss) or tpl_miss
            note = ""
            if miss:
                note = '<span class="miss">包源缺：%s</span>' % html.escape(" ".join(miss))
            if tpl_miss:
                note += ('<span class="miss">缺模板 %s（把对应烧录包放进 /data/template/）</span>'
                         % html.escape(it["template"]))
            rows.append(
                '<label class="opt%s"><input type="checkbox" name="item" value="%s"%s%s>'
                '<span class="optbody"><span class="t">%s</span><span class="d">%s</span>%s</span></label>'
                % (" dead" if dead else "", it["id"],
                   " checked" if it.get("default") and not dead else "",
                   " disabled" if dead else "",
                   html.escape(it["name"]), html.escape(it["desc"]), note)
            )
        tag = '<span class="tag">单选</span>' if g.get("mode") == "single" else ""
        hint = g.get("note") or ("只能选一个，避免两个组网服务抢路由" if g.get("mode") == "single" else "按需勾选，互不冲突")
        gid = g["id"]
        group_html.append(
            '<section class="grp-panel%s" data-group="%s" id="grp-%s" role="tabpanel" aria-label="%s"%s>'
            '<div class="grphead"><b>%s</b>%s<span class="ghint">%s</span></div>'
            '<div class="opts">%s</div></section>'
            % (" active" if idx == 0 else "", gid, gid, html.escape(g["name"]),
               "" if idx == 0 else " hidden", html.escape(g["name"]), tag, html.escape(hint),
               "".join(rows))
        )
        short = g.get("short") or g["name"]
        tab_html.append(
            '<button type="button" class="cattab%s" data-group="%s" role="tab" aria-selected="%s" aria-controls="grp-%s">%s <span class="cnt"></span></button>'
            % (" active" if idx == 0 else "", gid, "true" if idx == 0 else "false", gid, html.escape(short))
        )
    tools = static_files()
    if tools:
        rows = []
        for f in tools:
            rows.append(
                '<p style="margin:0 0 10px"><a href="/files/%s"><b>%s</b></a> '
                '<span class="mut">%.1f MB</span><br>'
                '<span class="mut" style="font-family:ui-monospace,monospace;font-size:11.5px">'
                'sha256 %s</span></p>'
                % (html.escape(f["name"]), html.escape(f["name"]),
                   f["size"] / 1048576, f["sha256"])
            )
        tools_link = '<a href="#" id="toolsLink" class="tools-link" title="查看刷机工具下载与校验值">刷机工具 ↗</a>'
        tools_tpl = (
            '<template id="toolsTpl"><p style="margin:0 0 10px;font-size:13px;color:var(--mut)">'
            'Amlogic 官方 USB Burning Tool，我们只做内网镜像转发，不改它。'
            '安装时它会装驱动（WorldCup Device），杀毒软件可能报风险，属正常现象。'
            '下完先对一下 sha256 再双击。</p>%s</template>' % "".join(rows)
        )
    else:
        tools_link = ""
        tools_tpl = ""
    d = CUSTOM_DEFAULTS
    custom_html = (
        '<details class="card fold foldcard"><summary><span>后台与网络</span>'
        '<span class="tag">写进固件，首启生效</span>'
        '<span class="mut">默认值已填，点开修改主机名前缀、后台地址、密码和 WiFi</span></summary>'
        '<p class="hint">这几项在第一次开机时应用一次（改的是 uci 配置，之后你在 LuCI 里怎么改都行，'
        '升级固件也不会被顶回去）。WiFi 那两项现在都有默认值——玩客云本体没有无线，'
        '插上 USB 网卡才会自动开 AP，所以默认值平时不生效，插卡即用。</p>'
        '<div class="grid">'
        '<div class="fld"><label>品牌 / 主机名前缀（留空=OpenWrt）</label>'
        '<input id="brand" name="brand" value="%s" placeholder="OpenWrt"></div>'
        '<div class="fld"><label>后台地址（LAN IP）</label>'
        '<input id="lan_ip" name="lan_ip" value="%s" placeholder="192.168.23.1" inputmode="decimal"></div>'
        '<div class="fld"><label>后台密码（root）</label>'
        '<input id="root_password" name="root_password" value="%s" placeholder="admin"></div>'
        '<div class="fld"><label>WiFi 名称（留空=自动）</label>'
        '<input id="wifi_ssid" name="wifi_ssid" value="%s" placeholder="留空=OpenWrt-XXXXXX">'
        '<div class="e"></div></div>'
        '<div class="fld"><label>WiFi 密码（≥8 位）</label>'
        '<input id="wifi_key" name="wifi_key" value="%s" placeholder="12345678">'
        '<div class="e"></div></div>'
        '</div>'
        '<p class="hint" style="margin:10px 0 0">主机名在首次开机时按本机网卡 MAC 自动生成：'
        '<b>&lt;前缀&gt;-&lt;MAC后6位&gt;</b>（如 OpenWrt-A1B2C3），多台设备不重名；之后在 LuCI 里改过不会被覆盖。'
        'WiFi 名称留空时按网卡自己算：'
        '<b>OpenWrt-&lt;网卡MAC后6位&gt;-2.4G</b> / <b>-5G</b>，一眼能看出连哪个频段。'
        '默认密码 <code>12345678</code> 是公开的，连上后请到无线设置里改掉。</p>'
        '</details>'
        % (html.escape(str(d.get("brand") or "OpenWrt")),
           html.escape(str(d.get("lan_ip") or "192.168.23.1")),
           html.escape(str(d.get("root_password") or "admin")),
           html.escape(str(d.get("wifi_ssid") or "")),
           html.escape(str(d.get("wifi_key") or "12345678")))
    )
    packages_json = json.dumps(RECIPES["base_packages"], ensure_ascii=False)
    excl_json = json.dumps(RECIPES["exclude_packages"], ensure_ascii=False)
    base_html = render_base_card()
    preset_rows = []
    for p in PRESETS:
        preset_rows.append(
            '<button type="button" class="btn2" data-preset="%s" title="%s">%s</button>'
            % (html.escape(p["id"]), html.escape(p["desc"]), html.escape(p["name"])))
    preset_html = ('<div class="preset-row">%s</div>' % "".join(preset_rows)) if preset_rows else ''
    select_html = (
        '<div class="card selectcard" id="selectCard">'
        '<div class="selhead"><div><h2>功能套餐</h2>'
        '<p class="hint">点选需要的功能，包与依赖自动合并；两种模式随时切换，已选内容互不影响。</p></div>'
        '<div class="modesw" role="tablist" aria-label="功能选择模式">'
        '<button type="button" class="modebtn active" id="modeBtnSimple" data-mode="simple" role="tab" aria-selected="true">傻瓜模式 <span class="cnt" id="modeSimpleN"></span></button>'
        '<button type="button" class="modebtn" id="modeBtnExpert" data-mode="expert" role="tab" aria-selected="false">专家模式 <span class="cnt" id="modeExpertN"></span></button>'
        '</div></div>'
        '<div class="mode-panel" id="simplePanel">'
        '<div class="presetline"><span class="presetlabel">一键方案</span>%s</div>'
        '<div class="selfilter" id="selSummary" style="display:none"></div>'
        '<div class="catwrap"><div class="cattabs" id="catTabs" role="tablist" aria-label="功能分类">%s</div></div>'
        '<div class="grp-panels" id="grpPanels">%s</div>'
        '</div>'
        '<div class="mode-panel" id="expertPanel" hidden>'
        '<p class="hint" style="margin:0">给知道包名/英文关键词的人用：可以搜 KWRT 源里全部可用包，'
        '选中后自动列出将补装的依赖和大约占用空间；不选就不用管这一段。'
        '常用功能在「傻瓜模式」里点选更简单。</p>'
        '<div class="expert-search">'
        '<input id="expert_q" placeholder="输入包名或英文描述，至少 2 个字符，例如 aria2 / wireguard / printer" autocomplete="off">'
        '<button type="button" class="btn2 mini" id="expert_go">搜索</button></div>'
        '<div id="expert_res"></div>'
        '<div class="expert-sel" style="margin-top:10px">'
        '<div class="hint" style="margin:0 0 4px">已选的专家包 <span id="expert_n">0</span> 个：</div>'
        '<div class="chips" id="expert_chips"><span class="mut" style="font-size:12.5px">还没有选择</span></div>'
        '<div id="expert_dep" class="depbox" style="display:none"></div></div>'
        '</div></div>'
        % (preset_html, "".join(tab_html), "".join(group_html))
    )
    cur_ver = BUILD_ID or VERSION
    cur_meta = {"commit": SHOW_COMMIT, "time": SHOW_TIME}
    return (PAGE.replace("__TOOLS_LINK__", tools_link)
                .replace("__TOOLS_TPL__", tools_tpl)
                .replace("__NAV__", nav)
                .replace("__NOTICE__", notice)
                .replace("__SELECT_CARD__", select_html)
                .replace("__VER_POP__", render_ver_pop())
                .replace("__VER__", html.escape(SHOW_VER))
                .replace("__VER_TIP__", html.escape(VER_TIP))
                .replace("__CUSTOM__", custom_html)
                .replace("__BASE_CARD__", base_html)
                .replace("__TPL_NAME__", html.escape(TEMPLATE_NAME))
                .replace("__GROUPS_JSON__", _js_json([
                    {"id": g["id"], "name": g["name"], "short": g.get("short") or g["name"],
                     "mode": g.get("mode", "multi"), "items": g["items"]} for g in RECIPES["groups"]]))
                .replace("__BASE_JSON__", _js_json(RECIPES["base_packages"]))
                .replace("__EXCL_JSON__", _js_json(RECIPES["exclude_packages"]))
                .replace("__PRESETS_JSON__", _js_json(PRESETS))
                .replace("__CHANGELOG_JSON__", _js_json(CHANGELOG))
                .replace("__CUR_VER_JSON__", _js_json(cur_ver))
                .replace("__CUR_META_JSON__", _js_json(cur_meta))
                .replace("__SHOW_VER_JSON__", _js_json(SHOW_VER)))


def render_base_card():
    """底座：不装就没法用、每台都要有的一层。只展示，不可勾选。"""
    pkgs = RECIPES["base_packages"]
    note = RECIPES.get("base_note") or ""
    wifi_note = RECIPES.get("wifi_note") or ""
    rows = []
    for p in pkgs:
        miss = bool(available_packages()) and p not in available_packages()
        rows.append('<span class="chip%s">%s</span>'
                    % (" miss" if miss else "", html.escape(p)))
    miss = sum(1 for r in rows if 'chip miss' in r)
    warn = (' <span class="st warn">缺 %d 个</span>' % miss) if miss else ''
    return ('<details class="card fold foldcard"><summary><span>底座</span><span class="tag">%d 个包</span>'
            '<span class="mut">固定层，不用选，点开看清单</span>%s</summary>'
            '<p class="hint" style="margin:0 0 10px">%s</p>'
            '<div class="chips">%s</div>'
            '<p class="hint" style="margin:12px 0 0">%s</p></details>'
            % (len(pkgs), warn, html.escape(note), "".join(rows), html.escape(wifi_note)))


_FLASH = {}
KEEP_PKGS = 3
DISK_MIN_GB = 4.0
DISK_SOFT_GB = 8.0


BUILD_STAGES = (
    ("prepare", "准备构建", 8),
    ("install", "安装软件包", 54),
    ("finalize", "收尾 rootfs", 12),
    ("image", "生成磁盘镜像", 16),
    ("package", "打包并校验", 10),
)
BUILD_INSTALL_EXPECTED = 540.0
_PROGRESS_CACHE = {}
_PROGRESS_CACHE_MAX = 64
_PROGRESS_LOCK = threading.Lock()


def _new_progress_state():
    return {
        "inode": None, "offset": 0, "partial": b"", "head": b"", "mtime": 0,
        "install_seen": False, "finalize_seen": False,
        "image_seen": False, "burn_seen": False, "ok_seen": False,
        "packages_done": 0, "current": "", "substage": "",
        "image_marks": 0, "stage_idx": 0,
    }


def _apply_progress_line(s, st):
    if st == "Installing packages...":
        if not s["install_seen"]:
            s["install_seen"] = True
            s["stage_idx"] = max(s["stage_idx"], 1)
    elif s["install_seen"] and not s["finalize_seen"] and st == "Finalizing root filesystem...":
        s["finalize_seen"] = True
        s["stage_idx"] = max(s["stage_idx"], 2)
    elif s["finalize_seen"] and not s["image_seen"] and st == "Building images...":
        s["image_seen"] = True
        s["stage_idx"] = max(s["stage_idx"], 3)
    elif s["image_seen"] and not s["burn_seen"] and st.startswith("$ ") and "build_burn.py" in st:
        s["burn_seen"] = True
        s["stage_idx"] = max(s["stage_idx"], 4)
    if st.startswith("OK "):
        s["ok_seen"] = True
    if s["install_seen"] and not s["finalize_seen"]:
        if st.startswith("Installing ") and " to root" in st:
            s["packages_done"] += 1
            m = re.match(r"^Installing (\S+)", st)
            s["current"] = "正在安装 " + (m.group(1) if m else st)
        elif st.startswith("Package ") and " installed in root is up to date" in st:
            s["packages_done"] += 1
            m = re.match(r"^Package (\S+)", st)
            s["current"] = "已是最新 " + (m.group(1) if m else st)
        elif st.startswith("Configuring ") and st.endswith("."):
            s["current"] = "正在配置 " + st[len("Configuring "):-1]
    if s["image_seen"] and not s["burn_seen"]:
        if st.startswith("Created filesystem with"):
            s["image_marks"] = max(s["image_marks"], 1)
        elif st.startswith("+ dd ") and "root.ext4" in st:
            s["image_marks"] = max(s["image_marks"], 2)
        elif st.startswith("Calculating checksums"):
            s["image_marks"] = max(s["image_marks"], 3)
    m = re.match(r"^\[(\d)/5\]\s*(.+)$", st)
    if m and s["burn_seen"]:
        s["substage"] = "[%s/5] %s" % (m.group(1), m.group(2).strip())


def _update_progress_state(log_path, s):
    """只读取日志新增的字节，避免每次轮询全量扫描（上限 10MB）。"""
    try:
        st = os.stat(log_path)
    except OSError:
        return s
    inode = (st.st_dev, st.st_ino)
    if s["inode"] != inode or st.st_size < s["offset"]:
        fresh = _new_progress_state()
        fresh["inode"] = inode
        s.clear()
        s.update(fresh)
    if st.st_size == s["offset"] and st.st_mtime_ns == s["mtime"]:
        return s
    try:
        with open(log_path, "rb") as fh:
            if s["head"]:
                fh.seek(0)
                if fh.read(len(s["head"])) != s["head"]:
                    fresh = _new_progress_state()
                    fresh["inode"] = inode
                    s.clear()
                    s.update(fresh)
            if not s["head"] and st.st_size > 0:
                fh.seek(0)
                s["head"] = fh.read(min(64, st.st_size))
            if st.st_size == s["offset"]:
                s["mtime"] = st.st_mtime_ns
                return s
            fh.seek(s["offset"])
            chunk = fh.read()
    except OSError:
        return s
    s["mtime"] = st.st_mtime_ns
    if not chunk:
        return s
    s["offset"] += len(chunk)
    buf = s["partial"] + chunk
    parts = buf.split(b"\n")
    s["partial"] = parts.pop()
    for raw in parts:
        line = raw.rstrip(b"\r").decode("utf-8", "replace").strip()
        if line:
            _apply_progress_line(s, line)
    return s


def _job_progress(job):
    """从任务日志的阶段标记推导页面进度；只读日志增量解析，不改 job 状态。"""
    status = job.get("status") or "queued"
    stages = [{"id": sid, "name": name, "state": "pending", "fill": 0.0}
              for sid, name, _w in BUILD_STAGES]
    if status == "done":
        for s in stages:
            s["state"] = "done"
            s["fill"] = 1.0
        return {"state": "done", "pct": 100, "stage_index": 4,
                "stage_name": "完成", "detail": "5 个阶段全部完成",
                "packages_done": 0, "substage": "", "stages": stages}
    if status == "queued":
        return {"state": "queued", "pct": 0, "stage_index": 0,
                "stage_name": "排队中", "detail": "等待前一个构建完成",
                "packages_done": 0, "substage": "", "stages": stages}

    log_path = job.get("log")
    if log_path:
        with _PROGRESS_LOCK:
            cached = _PROGRESS_CACHE.get(log_path)
            if cached is None:
                if len(_PROGRESS_CACHE) >= _PROGRESS_CACHE_MAX:
                    _PROGRESS_CACHE.pop(next(iter(_PROGRESS_CACHE)), None)
                cached = _new_progress_state()
                _PROGRESS_CACHE[log_path] = cached
            _update_progress_state(log_path, cached)
            snap = dict(cached)
    else:
        snap = _new_progress_state()

    install_seen = snap["install_seen"]
    finalize_seen = snap["finalize_seen"]
    image_seen = snap["image_seen"]
    burn_seen = snap["burn_seen"]
    ok_seen = snap["ok_seen"]
    packages_done = snap["packages_done"]
    current = snap["current"]
    substage = snap["substage"]
    image_marks = snap["image_marks"]
    stage_idx = snap["stage_idx"]
    if not burn_seen and job.get("stage") == "打包烧录包":
        stage_idx = max(stage_idx, 4)

    failed = status == "failed"
    if stage_idx == 0:
        active_fill = 0.35
        detail = "生成定制文件层并读取包索引"
    elif stage_idx == 1:
        active_fill = min(0.97, packages_done / BUILD_INSTALL_EXPECTED) if packages_done else 0.05
        detail = current or "正在安装软件包"
    elif stage_idx == 2:
        active_fill = 0.5
        detail = "清理软链并启用系统服务"
    elif stage_idx == 3:
        active_fill = (0.25, 0.5, 0.75, 0.95)[max(0, min(3, image_marks))]
        detail = "生成并写入磁盘镜像" + (" · 校验中" if image_marks >= 3 else "")
    else:
        m = re.search(r"^\[(\d)/5\]", substage)
        sub_no = int(m.group(1)) if m else 0
        active_fill = (0.05, 0.12, 0.32, 0.52, 0.72, 0.90)[max(0, min(5, sub_no))]
        if ok_seen:
            active_fill = 0.98
        detail = substage or "拆盘、套模板、打包并校验"
    if failed and active_fill < 0.05:
        active_fill = 0.0

    cum = [0]
    for _sid, _name, w in BUILD_STAGES:
        cum.append(cum[-1] + w)
    pct = cum[stage_idx] + (cum[stage_idx + 1] - cum[stage_idx]) * active_fill
    pct = max(0, min(99 if not failed else 100, int(round(pct))))

    for i, s in enumerate(stages):
        if i < stage_idx:
            s["state"] = "done"
            s["fill"] = 1.0
        elif i == stage_idx:
            s["state"] = "failed" if failed else "active"
            s["fill"] = round(active_fill, 3)
    return {"state": "failed" if failed else "active", "pct": pct,
            "stage_index": stage_idx, "stage_name": BUILD_STAGES[stage_idx][1],
            "detail": detail, "packages_done": packages_done,
            "substage": substage, "stages": stages}


def public_job(job):
    """对外/页面可见的字段。绝不带 root 密码。"""
    out = {k: v for k, v in job.items() if k not in ("log", "custom", "template", "t0")}
    out["has_password"] = bool((job.get("custom") or {}).get("root_password"))
    return out


def v1_job(job):
    """v1 契约：顶层只有四个状态词，中文阶段放 detail。"""
    files = []
    for f in (job.get("files") or []):
        files.append({"name": f.get("name"), "size": f.get("size"),
                      "sha256": f.get("sha256"),
                      "url": "/v1/builds/%s/files/%s" % (job.get("id"), f.get("name"))})
    return {"id": job.get("id"), "state": job.get("status"),
            "detail": job.get("stage") or job.get("error") or "",
            "created_at": job.get("created"),
            "ref": job.get("ref") or "",
            "files": files,
            "error": job.get("error") or "",
            "reclaimed": bool(job.get("reclaimed"))}


def _save_job(job):
    """落盘一份 job 状态（不含 root 密码）。重启后外部系统还能查到老 id。"""
    try:
        j = {k: v for k, v in job.items() if k != "log"}
        c = dict(job.get("custom") or {})
        if c.get("root_password"):
            c["root_password"] = ""
            j["has_password"] = True
        j["custom"] = c
        path = os.path.join(JOBS_DIR, job["id"] + ".json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(j, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except Exception as exc:  # noqa: BLE001
        print("[job] 落盘失败 %s: %r" % (job.get("id"), exc), flush=True)


def _load_jobs():
    """启动时把历史 job 读回来。上次没跑完的一律标失败——别假装它还在跑。"""
    n = 0
    try:
        names = os.listdir(JOBS_DIR)
    except OSError:
        return 0
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(JOBS_DIR, name)
        try:
            with open(path, encoding="utf-8") as fh:
                job = json.load(fh)
        except (OSError, ValueError):
            continue
        jid = job.get("id") or name[:-5]
        job["id"] = jid
        job["log"] = os.path.join(JOBS_DIR, jid + ".log")
        job["t0"] = time.time()
        if job.get("status") in ("queued", "running"):
            job["status"] = "failed"
            job["error"] = "容器重启，这个构建中断了，请重新提交"
            _save_job(job)
        _jobs[jid] = job
        n += 1
    return n


def disk_free_gb():
    return shutil.disk_usage(DATA_DIR).free / 1e9


def _reclaim_job_logs(now_t=None):
    """清旧任务日志：保留最近 JOB_LOG_KEEP 个 + 运行中/队列中 + 标记保留的；不动 json/包体/manifest。"""
    now_t = time.time() if now_t is None else now_t
    jobs = list(_jobs.values())
    jobs.sort(key=lambda j: j.get("finished_ts") or j.get("created_ts") or 0, reverse=True)
    keep_ids = set()
    for idx, j in enumerate(jobs):
        pinned = bool(j.get("pinned")) or (j.get("pin_until") or 0) > now_t
        if idx < JOB_LOG_KEEP or pinned or j.get("status") in ("running", "queued"):
            keep_ids.add(j.get("id"))
    removed = 0
    try:
        names = os.listdir(JOBS_DIR)
    except OSError:
        return 0
    for name in names:
        if not name.endswith(".log"):
            continue
        jid = name[:-4]
        if jid in keep_ids:
            continue
        try:
            os.remove(os.path.join(JOBS_DIR, name))
            removed += 1
        except OSError:
            pass
    if removed:
        print("[reclaim] 清掉 %d 个旧任务日志（保留最近 %d 个/运行中/保留中的）"
              % (removed, JOB_LOG_KEEP), flush=True)
    return removed


def reclaim(keep=None):
    """回收旧包和旧任务日志：留最近 keep 个成功包 + 所有被标记保留的。失败的目录整删。

    在每次构建开始前跑；包体只动 img.gz，日志删超过 JOB_LOG_KEEP 的旧 .log；
    manifest 和 job JSON 留着。
    """
    keep = KEEP_PKGS if keep is None else keep
    now_t = time.time()
    done = [j for j in _jobs.values() if j.get("status") == "done"]
    done.sort(key=lambda j: j.get("finished_ts") or j.get("created_ts") or 0, reverse=True)
    kept = 0
    for j in done:
        pinned = bool(j.get("pinned")) or (j.get("pin_until") or 0) > now_t
        if pinned or kept < keep:
            kept += 1
            continue
        d = os.path.join(OUT_DIR, j["id"])
        if not os.path.isdir(d):
            continue
        hit = False
        for name in os.listdir(d):
            if name.endswith(".img.gz"):
                try:
                    os.remove(os.path.join(d, name))
                    hit = True
                except OSError:
                    pass
        if hit:
            j["reclaimed"] = _now()
            _save_job(j)
            print("[reclaim] 回收 %s 的包体（成功包只留最近 %d 个）" % (j["id"], keep), flush=True)
    for j in list(_jobs.values()):
        if j.get("status") == "failed" and not j.get("pinned"):
            shutil.rmtree(os.path.join(OUT_DIR, j["id"]), ignore_errors=True)
    # 没有 job 记录的目录（老版本遗留、或 json 被删）也一并清掉，
    # 否则它们永远不在回收范围内，只涨不消。
    try:
        known = set(_jobs)
        for name in os.listdir(OUT_DIR):
            p = os.path.join(OUT_DIR, name)
            if os.path.isdir(p) and name not in known:
                shutil.rmtree(p, ignore_errors=True)
                print("[reclaim] 清掉没有记录的目录 %s" % name, flush=True)
    except OSError:
        pass
    _reclaim_job_logs(now_t)


def keys_ctx():
    jobs = sorted(_jobs.values(), key=lambda j: j.get("created_ts") or 0, reverse=True)
    return {"keys": authn.list_keys(), "jobs": jobs, "audit": authn.audit_tail(6)}


def build_meta():
    items = []
    for g in RECIPES["groups"]:
        for it in g["items"]:
            items.append({"id": it["id"], "name": it["name"], "desc": it.get("desc", ""),
                          "group": g["id"], "single": g.get("mode") == "single",
                          "default": bool(it.get("default")),
                          "packages": it["packages"]})
    return {"profile": RECIPES["profile"], "template": TEMPLATE_NAME,
            "defaults": {k: v for k, v in CUSTOM_DEFAULTS.items() if k != "root_password"},
            "custom_fields": ["brand", "lan_ip", "root_password", "wifi_ssid", "wifi_key"],
            "groups": [{"id": g["id"], "name": g["name"], "mode": g.get("mode", "multi")}
                       for g in RECIPES["groups"]],
            "items": items, "base_packages": RECIPES["base_packages"],
            "exclude_packages": RECIPES["exclude_packages"],
            "presets": PRESETS,
            "extra_packages_supported": True}


def diag_data():
    """诊断要回答「为什么不能构建」，不是把原始材料堆出去。"""
    checks = {}

    def add(name, state, msg):
        checks[name] = {"state": state, "message": msg}

    ib = os.path.isfile(os.path.join(IB_DIR, "Makefile"))
    add("imagebuilder", "ok" if ib else "down",
        "ImageBuilder 在" if ib else "ImageBuilder 没挂进来：%s 缺 Makefile" % IB_DIR)
    feed_pk = os.path.join(IB_DIR, "packages", "Packages")
    try:
        with open(feed_pk, encoding="utf-8", errors="replace") as fh:
            n = sum(1 for ln in fh if ln.startswith("Package: "))
        add("feed", "ok" if n else "degraded",
            "本地包源 %d 个包" % n if n else "本地包源索引是空的")
    except OSError:
        add("feed", "unknown", "读不到包源索引（不是 0 个包，是查不到）")
    tpl = os.path.isfile(TEMPLATE)
    add("template", "ok" if tpl else "down",
        "烧录模板在" if tpl else "缺烧录模板 %s" % TEMPLATE)
    add("worker", "ok" if _worker_started else "down",
        "构建线程在跑" if _worker_started else "构建线程没起来")
    free = disk_free_gb()
    add("disk", "ok" if free >= DISK_SOFT_GB else ("degraded" if free >= DISK_MIN_GB else "down"),
        "剩余 %.1fG（低于 %.0fG 自动回收，低于 %.0fG 拒绝入队）" % (free, DISK_SOFT_GB, DISK_MIN_GB))
    add("queue", "ok", "队列里 %d 个任务" % len(_queue))
    done = [j for j in _jobs.values() if j.get("status") == "done"]
    done.sort(key=lambda j: j.get("finished_ts") or 0, reverse=True)
    if done:
        add("last_build", "ok", "最近成功：%s（%s）" % (done[0]["id"], done[0].get("finished") or "?"))
    else:
        add("last_build", "unknown", "还没有成功构建过")
    verdict = "ok"
    if any(c["state"] == "down" for c in checks.values()):
        verdict = "down"
    elif any(c["state"] in ("degraded", "unknown") for c in checks.values()):
        verdict = "degraded"
    return {"verdict": verdict, "checks": checks, "version": VERSION}


def prepare_build(payload, origin="page", key_id=None):
    """页面和 /v1 共用的一套校验。返回 (job, (http_code, error_code, message))。"""
    items = payload.get("items") or []
    if not isinstance(items, list):
        return None, (400, "bad_request", "items 要是数组")
    if not items:
        items = [i["id"] for i in ITEMS.values() if i.get("default")]
    unknown = [i for i in items if i not in ITEMS]
    if unknown:
        return None, (400, "bad_request", "不认识的项：%s（先 GET /v1/meta 看能勾什么）" % ", ".join(map(str, unknown[:5])))
    gaps = {}
    for i in items:
        m = missing_for(i)
        if m:
            gaps[i] = m
    if gaps:
        detail = "；".join("%s 缺 %s" % (k, " ".join(v)) for k, v in gaps.items())
        return None, (400, "bad_request", "包源里没有这些包，编出来会失败：" + detail)
    extra_packages, xerr = clean_pkg_list(payload.get("extra_packages"),
                                          maxn=120, label="extra_packages")
    if xerr:
        return None, (400, "bad_request", xerr)
    excluded_set = set(RECIPES["exclude_packages"])
    hit_excl = [p for p in extra_packages if p in excluded_set]
    if hit_excl:
        return None, (400, "bad_request",
                      "这些包被固定排除，不能通过专家模式添加：" + " ".join(hit_excl))
    have = available_packages()
    miss_extra = [p for p in extra_packages if have and p not in have]
    if miss_extra:
        return None, (400, "bad_request",
                      "专家模式选的包不在包源里：" + " ".join(miss_extra[:10]))
    custom, err = clean_custom(payload.get("custom"))
    if err:
        return None, (400, "bad_request", err)
    if not os.path.isfile(os.path.join(IB_DIR, "Makefile")):
        return None, (503, "builder_unavailable", "ImageBuilder 没挂进来：%s 缺 Makefile" % IB_DIR)
    if not os.path.isfile(TEMPLATE):
        return None, (503, "template_missing", "缺烧录模板：把玩客云烧录包放到 %s" % TEMPLATE)

    free = disk_free_gb()
    if free < DISK_MIN_GB:
        reclaim(keep=1)
        free = disk_free_gb()
        if free < DISK_MIN_GB:
            return None, (503, "disk_low", "磁盘只剩 %.1fG，低于 %.0fG，不再接新构建" % (free, DISK_MIN_GB))
    elif free < DISK_SOFT_GB:
        reclaim(keep=1)

    jid = uuid.uuid4().hex[:10]
    now_ts = int(time.time())
    job = {"id": jid, "status": "queued", "detail": "排队中",
           "created": _now(), "created_ts": now_ts,
           "items": items, "extra_packages": extra_packages,
           "packages": collect_packages(items, extra_packages),
           "custom": custom, "template": TEMPLATE, "template_name": TEMPLATE_NAME,
           "t0": time.time(), "files": [], "origin": origin, "key_id": key_id or "",
           "pin_until": (now_ts + 7 * 86400) if origin == "api" else 0}
    return job, None


class Handler(BaseHTTPRequestHandler):
    server_version = "meson8b-builder/" + VERSION

    def _nav(self, active=""):
        return webui.nav_html(active)

    # ------------------------------------------------------------ 基础设施

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)
        return True

    def _json(self, code, obj, extra=None):
        return self._send(code, json.dumps(obj, ensure_ascii=False), extra=extra)

    def _ok(self, data, code=200):
        return self._json(code, {"ok": True, "data": data})

    def _errv1(self, http, code, msg):
        return self._json(http, {"ok": False, "error": {"code": code, "message": msg}})

    def _redirect(self, to):
        return self._send(303, "", "text/plain; charset=utf-8", {"Location": to})

    def _html(self, code, body, ctype="text/html; charset=utf-8", extra=None):
        return self._send(code, body, ctype, extra)

    def _ip(self):
        """来源地址：默认只认直连，只有显式配了信任层数才采信转发头。"""
        peer = self.client_address[0]
        trust = int(os.environ.get("TRUST_PROXY_HOPS") or 0)
        if trust > 0:
            xff = (self.headers.get("X-Forwarded-For") or "").split(",")
            xff = [x.strip() for x in xff if x.strip()]
            if xff:
                return xff[-min(trust, len(xff))]
        return peer

    def _cookie(self, name):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                if k.strip() == name:
                    return v.strip()
        return None

    def _session(self):
        return self._cookie("mbx_sess")

    def _form(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8", "replace") if n else ""
        return {k: v[0] for k, v in parse_qs(raw).items()}

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        return json.loads(raw or b"{}")

    def _csrf_ok(self):
        """同源校验：Origin/Referer 的 host 必须与本站一致；都没有则要求自定义头。"""
        host = (self.headers.get("Host") or "").split(":")[0]
        for hdr in ("Origin", "Referer"):
            val = self.headers.get(hdr)
            if val:
                try:
                    return urlparse(val).hostname == host
                except ValueError:
                    return False
        return (self.headers.get("X-Requested-With") or "") != ""

    def _authed_page(self):
        """页面鉴权：没设过密码先去设置，没登录去登录。返回 True 表示可以继续。"""
        if authn.setup_needed():
            self._redirect("/setup")
            return False
        if not authn.session_ok(self._session()):
            self._redirect("/login")
            return False
        return True

    # ------------------------------------------------------------ GET

    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path == "/healthz":
                return self._healthz()
            if path.startswith("/v1/"):
                return self._v1_get(path)
            if path in ("/setup", "/login", "/recover"):
                return self._auth_page(path)
            if path == "/":
                if not self._authed_page():
                    return
                return self._html(200, render_page(self._nav()))
            if path == "/admin/keys":
                if not self._authed_page():
                    return
                return self._html(200, render_keys_page(self._nav(), self._flash_take()))
            if path == "/admin/username":
                if not self._authed_page():
                    return
                return self._html(200, render_username_page(self._nav(),
                                                            authn.current_user(),
                                                            self._flash_take()))
            if path == "/admin/password":
                if not self._authed_page():
                    return
                return self._html(200, render_password_page(self._nav(), self._flash_take()))
            if path == "/api-doc":
                if not self._authed_page():
                    return
                return self._html(200, render_api_doc(self._nav()))
            if path == "/api/packages/search":
                if not self._authed_page():
                    return
                q = (parse_qs(urlparse(self.path).query).get("q") or [""])[0]
                items = search_packages(q)
                meta, _prov = package_meta()
                return self._json(200, {"q": q, "items": items, "indexed": len(meta)})
            if path == "/api/jobs":
                if not self._authed_page():
                    return
                with _lock:
                    data = [public_job(j) for j in _jobs.values()]
                data.sort(key=lambda j: j.get("created_ts") or 0, reverse=True)
                return self._json(200, data)
            if path.startswith("/api/job/"):
                if not self._authed_page():
                    return
                jid = path.rsplit("/", 1)[-1]
                job = _jobs.get(jid)
                if not job:
                    return self._json(404, {"error": "no such job"})
                out = public_job(job)
                out["progress"] = _job_progress(job)
                if job.get("status") == "running":
                    out["elapsed"] = round(time.time() - job["t0"], 1)
                if job.get("log") and os.path.isfile(job["log"]):
                    with open(job["log"], "rb") as fh:
                        fh.seek(0, os.SEEK_END)
                        fh.seek(max(0, fh.tell() - 4000))
                        out["tail"] = fh.read().decode("utf-8", "replace")
                return self._json(200, out)
            if path.startswith("/files/"):
                if not self._authed_page():
                    return
                name = path[len("/files/"):]
                if "/" in name or name.startswith(".") or ".." in name:
                    return self._json(400, {"error": "bad name"})
                fp = os.path.join(STATIC_DIR, name)
                if not os.path.isfile(fp):
                    return self._json(404, {"error": "gone"})
                return self._send_file(fp, name)
            if path.startswith("/out/"):
                if not self._authed_page():
                    return
                parts = path.split("/")
                if len(parts) != 4:
                    return self._json(404, {"error": "bad path"})
                _, _, jid, name = parts
                if "/" in name or ".." in name or "/" in jid:
                    return self._json(400, {"error": "bad name"})
                fp = os.path.join(OUT_DIR, jid, name)
                if not os.path.isfile(fp):
                    return self._json(404, {"error": "gone"})
                return self._send_file(fp, name)
            return self._json(404, {"error": "not found"})
        except Exception as exc:  # noqa: BLE001
            print("[http] GET %s -> %r" % (path, exc), flush=True)
            return self._json(500, {"error": "internal: %s" % exc})

    def _healthz(self):
        ib_ok = os.path.isfile(os.path.join(IB_DIR, "Makefile"))
        _pk = os.path.join(IB_DIR, "packages", "Packages")
        try:
            with open(_pk, encoding="utf-8", errors="replace") as _fh:
                feed_n = sum(1 for _l in _fh if _l.startswith("Package: "))
            feed_state = "ok" if feed_n else "empty"
        except OSError:
            feed_n = None
            feed_state = "unknown"   # 读不到不等于没有，别撒谎成 0
        st = shutil.disk_usage(DATA_DIR)
        return self._json(200, {
            "status": "ok" if ib_ok else "degraded",
            "version": VERSION, "build_id": BUILD_ID,
            "build_commit": BUILD_COMMIT, "build_time": BUILD_TIME,
            "imagebuilder": ib_ok,
            "feed_packages": feed_n, "feed_state": feed_state,
            "burn_ready": os.path.isfile(TEMPLATE) and os.path.isfile(BURN_SCRIPT),
            "disk_free_gb": round(st.free / 1e9, 1),
            "queue": len(_queue),
            "setup_needed": authn.setup_needed(),
        })

    # ------------------------------------------------------------ 文件下载（支持 Range）

    def _send_file(self, fp, name):
        size = os.path.getsize(fp)
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range") or ""
        if rng.startswith("bytes="):
            try:
                a, b = rng[6:].split("-", 1)
                if a:
                    start = int(a)
                if b:
                    end = int(b)
                if start < 0 or start >= size or end < start:
                    return self._send(416, "", "text/plain",
                                      {"Content-Range": "bytes */%d" % size})
                end = min(end, size - 1)
                code = 206
            except ValueError:
                start, end, code = 0, size - 1, 200
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(length))
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % name)
        self.send_header("Accept-Ranges", "bytes")
        if code == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        with open(fp, "rb") as fh:
            fh.seek(start)
            left = length
            while left > 0:
                buf = fh.read(min(262144, left))
                if not buf:
                    break
                self.wfile.write(buf)
                left -= len(buf)

    # ------------------------------------------------------------ 登录 / 设置 / 恢复

    def _auth_page(self, path):
        if path == "/setup":
            if not authn.setup_needed():
                return self._redirect("/login")
            return self._html(200, render_setup_page("", self._flash_take()))
        if authn.setup_needed():
            return self._redirect("/setup")
        if path == "/login":
            return self._html(200, render_login_page("", self._flash_take(),
                                                    authn.current_user()))
        ok, why = authn.recovery_state()
        return self._html(200, render_recover_page(why, ok, self._flash_take()))

    def _flash(self, msg, kind="ok"):
        """一次性提示：放进内存表，取走即删。避免刷新页面重复提交。"""
        fid = uuid.uuid4().hex[:12]
        _FLASH[fid] = (msg, kind, time.time())
        for k, v in list(_FLASH.items()):
            if time.time() - v[2] > 600:
                _FLASH.pop(k, None)
        return fid

    def _flash_take(self):
        fid = (parse_qs(urlparse(self.path).query).get("m") or [""])[0]
        if fid and fid in _FLASH:
            return _FLASH.pop(fid)
        return None

    # ------------------------------------------------------------ POST

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if path.startswith("/v1/"):
                return self._v1_post(path)
            if path == "/setup":
                return self._post_setup()
            if path == "/login":
                return self._post_login()
            if path == "/logout":
                return self._post_logout()
            if path == "/recover":
                return self._post_recover()
            if path == "/admin/username":
                return self._post_username()
            if path == "/admin/password":
                return self._post_password()
            if path == "/admin/keys":
                return self._post_keys()
            if path == "/admin/job":
                return self._post_job_admin()
            if path == "/api/packages/deps":
                return self._post_pkg_deps()
            if path == "/api/build":
                return self._post_build_page()
            return self._json(404, {"error": "not found"})
        except Exception as exc:  # noqa: BLE001
            print("[http] POST %s -> %r" % (path, exc), flush=True)
            return self._json(500, {"error": "internal: %s" % exc})

    def _bad_pw(self, pw):
        if not pw or len(pw) < 8:
            return "密码至少 8 位"
        if len(pw) > 200:
            return "密码太长了"
        return None

    def _post_setup(self):
        f = self._form()
        pw, pw2 = f.get("pw") or "", f.get("pw2") or ""
        user = (f.get("user") or "admin").strip() or "admin"
        err = self._bad_pw(pw) or ("两次输入不一致" if pw != pw2 else None)
        if not err and not authn.valid_user(user):
            err = "用户名 2–32 位，只能用字母、数字、点、下划线、横线"
        if err:
            return self._html(400, render_setup_page(err, None))
        token, err = authn.create_admin(pw, user)
        if err:
            return self._html(409, render_login_page("管理员密码已经设置过了，请直接登录。", None))
        authn.audit("human", authn.current_user(), self._ip(), "admin.setup")
        return self._html(303, "", "text/plain", {
            "Location": "/", "Set-Cookie": "mbx_sess=%s; Path=/; HttpOnly; SameSite=Lax" % token})

    def _post_login(self):
        ip = self._ip()
        left = authn.blocked(ip)
        if left:
            authn.audit("human", "?", ip, "admin.login", "rate_limited", "locked %ds" % left)
            return self._html(429, render_login_page("尝试次数过多，请 %d 秒后再试。" % left, None))
        f = self._form()
        token, err = authn.login(f.get("pw") or "", (f.get("user") or "").strip())
        if err:
            n = authn.fail(ip)
            authn.audit("human", "?", ip, "admin.login", "bad_password", "第 %d 次" % n)
            msg = "用户名或密码不对。"
            l2 = authn.blocked(ip)
            if l2:
                msg += "连续出错，已锁定 %d 秒。" % l2
            return self._html(401, render_login_page(msg, None))
        authn.clear(ip)
        authn.audit("human", authn.current_user(), ip, "admin.login")
        return self._html(303, "", "text/plain", {
            "Location": "/", "Set-Cookie": "mbx_sess=%s; Path=/; HttpOnly; SameSite=Lax" % token})

    def _post_logout(self):
        if not self._csrf_ok():
            return self._json(403, {"error": "csrf"})
        tok = self._session()
        if tok:
            authn.logout(tok)
        authn.audit("human", authn.current_user(), self._ip(), "admin.logout")
        return self._html(303, "", "text/plain", {
            "Location": "/login", "Set-Cookie": "mbx_sess=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"})

    def _post_recover(self):
        ip = self._ip()
        left = authn.blocked(ip)
        if left:
            return self._html(429, render_recover_page("尝试次数过多，请稍后再试。", False, None))
        f = self._form()
        pw, pw2 = f.get("pw") or "", f.get("pw2") or ""
        err = self._bad_pw(pw) or ("两次输入不一致" if pw != pw2 else None)
        if not err:
            err = authn.reset_password_via_recovery(f.get("code") or "", pw)
        if err:
            n = authn.fail(ip)
            authn.audit("recovery", "-", ip, "admin.recover", "failed", "第 %d 次" % n)
            ok, why = authn.recovery_state()
            return self._html(400, render_recover_page(err + " " + why, ok, None))
        authn.clear(ip)
        authn.audit("recovery", "-", ip, "admin.recover")
        return self._html(303, "", "text/plain", {"Location": "/login?m=" + self._flash("密码已重设，请用新密码登录。")})

    def _post_username(self):
        if not self._authed_page():
            return
        if not self._csrf_ok():
            return self._json(403, {"error": "csrf"})
        f = self._form()
        new = (f.get("user") or "").strip()
        err = authn.change_user(new, f.get("pw") or "")
        if err:
            authn.audit("human", authn.current_user(), self._ip(),
                        "admin.username", "failed", err)
            return self._html(400, render_username_page(self._nav(),
                                                        authn.current_user(), (err, "bad")))
        authn.audit("human", new, self._ip(), "admin.username", "ok")
        return self._html(303, "", "text/plain",
                          {"Location": "/admin/username?m=" + self._flash("用户名已改成 %s。" % new)})

    def _post_password(self):
        if not self._authed_page():
            return
        if not self._csrf_ok():
            return self._json(403, {"error": "csrf"})
        f = self._form()
        new, new2 = f.get("new") or "", f.get("new2") or ""
        err = self._bad_pw(new) or ("两次输入不一致" if new != new2 else None)
        if not err:
            err = authn.change_password(f.get("old") or "", new, self._session())
        if err:
            authn.audit("human", authn.current_user(), self._ip(), "admin.password", "failed", err)
            return self._html(400, render_password_page(self._nav(), (err, "bad")))
        authn.audit("human", authn.current_user(), self._ip(), "admin.password")
        return self._html(303, "", "text/plain",
                          {"Location": "/admin/password?m=" + self._flash("密码已改，其他设备的登录已全部失效。")})

    def _post_keys(self):
        if not self._authed_page():
            return
        if not self._csrf_ok():
            return self._json(403, {"error": "csrf"})
        f = self._form()
        action = f.get("action") or ""
        ip = self._ip()
        if action == "create":
            name = (f.get("name") or "").strip()[:40] or "未命名"
            scopes = [s for s in ("read", "build", "download", "diag") if f.get("scope_" + s)]
            if not scopes:
                return self._html(400, render_keys_page(self._nav(), ("至少要勾一个范围", "bad")))
            try:
                days = int(f.get("days") or 90)
                per_hour = int(f.get("per_hour") or 4)
            except ValueError:
                return self._html(400, render_keys_page(self._nav(), ("有效期和上限要填整数", "bad")))
            days = max(1, min(days, 180))
            per_hour = max(1, min(per_hour, 50))
            plain, meta = authn.create_key(name, scopes, days, per_hour)
            authn.audit("human", authn.current_user(), ip, "key.create", "ok", "%s %s" % (meta["id"], ",".join(scopes)))
            html_msg = (
                '<div class="card warn"><h2>新 Key 只显示这一次</h2>'
                '<p class="hint">关掉这个页面就再也看不到了，丢了只能重新签发。</p>'
                '<div class="base" id="newkey">%s</div>'
                '<p style="margin-top:10px"><button class="btn2" onclick="navigator.clipboard.writeText('
                "document.getElementById('newkey').textContent)\">复制</button></p>"
                '<p class="hint">名称 %s · 范围 %s · 有效期至 %s</p></div>'
                % (html.escape(plain), html.escape(name), html.escape(", ".join(scopes)),
                   authn.ts_str(meta["expires_at"])))
            return self._html(200, render_keys_page(self._nav(), None, extra_html=html_msg))
        if action in ("revoke", "delete", "extend"):
            kid = f.get("id") or ""
            if action == "revoke":
                ok = authn.revoke_key(kid)
                note = "作废" if ok else "没这个 Key 或已作废"
            elif action == "delete":
                ok = authn.delete_key(kid)
                note = "已删除" if ok else "只有已作废的 Key 才能删除"
            else:
                exp, err = authn.extend_key(kid)
                ok = bool(exp)
                note = ("延期到 " + authn.ts_str(exp)) if ok else err
            authn.audit("human", authn.current_user(), ip, "key." + action, "ok" if ok else "rejected", kid + " " + note)
            return self._html(303, "", "text/plain",
                              {"Location": "/admin/keys?m=" + self._flash(note, "ok" if ok else "bad")})
        return self._json(400, {"error": "unknown action"})

    def _post_job_admin(self):
        if not self._authed_page():
            return
        if not self._csrf_ok():
            return self._json(403, {"error": "csrf"})
        f = self._form()
        job = _jobs.get(f.get("id") or "")
        if not job:
            return self._html(404, render_keys_page(self._nav(), ("没有这个构建", "bad")))
        job["pinned"] = (f.get("action") == "pin")
        _save_job(job)
        authn.audit("human", authn.current_user(), self._ip(), "job.pin" if job["pinned"] else "job.unpin",
                    "ok", job["id"])
        return self._html(303, "", "text/plain",
                          {"Location": "/admin/keys?m=" + self._flash("已标记保留" if job["pinned"] else "已取消保留")})

    def _post_pkg_deps(self):
        if not self._authed_page():
            return
        if not self._csrf_ok():
            return self._json(403, {"error": "csrf"})
        try:
            payload = self._body()
        except ValueError:
            return self._json(400, {"error": "body 不是合法 JSON"})
        if not isinstance(payload, dict):
            return self._json(400, {"error": "body 要是对象"})
        packages, err = clean_pkg_list(payload.get("packages"), maxn=120, label="packages")
        if err:
            return self._json(400, {"error": err})
        existing = []
        raw_existing = payload.get("existing") or []
        if isinstance(raw_existing, list):
            for x in raw_existing:
                if isinstance(x, str) and not x.startswith("-") and PKG_NAME_RE.match(x):
                    existing.append(x)
        return self._json(200, resolve_pkg_deps(packages, existing))

    def _post_build_page(self):
        if not self._authed_page():
            return
        if not self._csrf_ok():
            return self._json(403, {"error": "csrf"})
        try:
            payload = self._body()
        except ValueError:
            return self._json(400, {"error": "body 不是合法 JSON"})
        if not isinstance(payload, dict):
            return self._json(400, {"error": "body 要是对象"})
        job, err = prepare_build(payload, origin="page")
        if err:
            http, code, msg = err
            return self._json(http, {"error": msg})
        with _lock:
            _jobs[job["id"]] = job
            _queue.append(job)
            pos = len(_queue)
        _save_job(job)
        authn.audit("human", authn.current_user(), self._ip(), "build.create", "ok", job["id"])
        return self._json(200, {"id": job["id"], "queue_pos": pos})

    # ------------------------------------------------------------ /v1 外部接口

    def _v1_auth(self, scope=None):
        auth = self.headers.get("Authorization") or ""
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        if not token:
            token = (parse_qs(urlparse(self.path).query).get("key") or [""])[0]
        k, err = authn.check_key(token)
        if err == "invalid_key":
            return None, self._errv1(401, "invalid_key", "凭据无效或已作废")
        if err == "expired_key":
            authn.audit("key", "-", self._ip(), "v1.auth", "expired_key")
            return None, self._errv1(401, "expired_key", "凭据已过期，请让管理员延期")
        if scope and scope not in (k.get("scopes") or []):
            authn.audit("key", k["id"], self._ip(), "v1.auth", "missing_scope", scope)
            return None, self._errv1(403, "missing_scope", "这个 Key 没有 %s 权限" % scope)
        return k, None

    def _v1_get(self, path):
        if path == "/v1/health":
            st = shutil.disk_usage(DATA_DIR)
            return self._ok({"status": "ok", "version": VERSION, "build_id": BUILD_ID,
                             "disk_free_gb": round(st.free / 1e9, 1),
                             "queue": len(_queue),
                             "imagebuilder": os.path.isfile(os.path.join(IB_DIR, "Makefile")),
                             "burn_ready": os.path.isfile(TEMPLATE) and os.path.isfile(BURN_SCRIPT)})
        if path == "/v1/meta":
            k, resp = self._v1_auth("read")
            if resp:
                return resp
            return self._ok(build_meta())
        if path == "/v1/diag":
            k, resp = self._v1_auth("diag")
            if resp:
                return resp
            return self._ok(diag_data())
        if path == "/v1/builds":
            k, resp = self._v1_auth("read")
            if resp:
                return resp
            q = parse_qs(urlparse(self.path).query)
            try:
                limit = max(1, min(int((q.get("limit") or ["20"])[0]), 200))
                offset = max(0, int((q.get("offset") or ["0"])[0]))
            except ValueError:
                return self._errv1(400, "bad_request", "limit/offset 要是整数")
            with _lock:
                items = [v1_job(j) for j in _jobs.values()
                         if not j.get("key_id") or j.get("key_id") == k["id"]]
            items.sort(key=lambda j: j.get("created_ts") or 0, reverse=True)
            return self._ok({"items": items[offset:offset + limit], "total": len(items),
                             "limit": limit, "offset": offset})
        if path.startswith("/v1/builds/"):
            rest = path[len("/v1/builds/"):].split("/")
            jid = rest[0]
            if len(rest) == 3 and rest[1] == "files":
                k, resp = self._v1_auth("download")
                if resp:
                    return resp
                name = rest[2]
                job = _jobs.get(jid)
                if not job:
                    return self._errv1(404, "not_found", "没有这个构建")
                if job.get("status") != "done":
                    return self._errv1(409, "conflict", "构建还没完成（%s）" % job.get("status"))
                fp = os.path.join(OUT_DIR, jid, name)
                if "/" in name or ".." in name or not os.path.isfile(fp):
                    return self._errv1(404, "not_found", "文件不在了，可能已被回收（默认只留最近 3 个）")
                authn.audit("key", k["id"], self._ip(), "v1.download", "ok", "%s %s" % (jid, name))
                return self._send_file(fp, name)
            k, resp = self._v1_auth("read")
            if resp:
                return resp
            job = _jobs.get(jid)
            if not job:
                return self._errv1(404, "not_found", "没有这个构建")
            out = v1_job(job)
            if job.get("status") == "running":
                out["elapsed"] = round(time.time() - job.get("t0", time.time()), 1)
            return self._ok(out)
        return self._errv1(404, "not_found", "没有这个接口")

    def _v1_post(self, path):
        if path != "/v1/builds":
            return self._errv1(404, "not_found", "没有这个接口")
        k, resp = self._v1_auth("build")
        if resp:
            return resp
        try:
            payload = self._body()
        except ValueError:
            return self._errv1(400, "bad_request", "body 不是合法 JSON")
        ref = str(payload.get("ref") or "").strip()[:64]
        if ref:
            with _lock:
                for j in _jobs.values():
                    if j.get("ref") == ref and j.get("key_id") == k["id"]:
                        return self._ok(v1_job(j))
        if authn.key_quota(k, need_build=True) == 0:
            authn.audit("key", k["id"], self._ip(), "v1.build", "rate_limited", ref)
            return self._json(429, {"ok": False, "error": {"code": "rate_limited",
                                                           "message": "这个 Key 每小时最多 %d 次构建"
                                                                      % int(k.get("per_hour") or 4)}},
                              {"Retry-After": "600"})
        job, err = prepare_build(payload, origin="api", key_id=k["id"])
        if err:
            http, code, msg = err
            authn.audit("key", k["id"], self._ip(), "v1.build", "rejected", msg)
            return self._errv1(http, code, msg)
        job["ref"] = ref
        with _lock:
            _jobs[job["id"]] = job
            _queue.append(job)
            pos = len(_queue)
        _save_job(job)
        authn.bump_build_total(k["id"])
        authn.audit("key", k["id"], self._ip(), "v1.build", "ok", "%s ref=%s" % (job["id"], ref or "-"))
        return self._ok({"id": job["id"], "state": "queued", "queue_pos": pos,
                         "created_at": job["created"]}, 202)


if __name__ == "__main__":
    print("[boot] version=%s build=%s" % (VERSION, BUILD_ID or "-"), flush=True)
    print("[boot] 读回历史构建 %d 条" % _load_jobs(), flush=True)
    _reclaim_job_logs()          # 启动时也清一次旧任务日志，避免重启后旧日志继续占盘
    print("[boot] 管理员口令：%s" % ("未设置，首访会引导设置" if authn.setup_needed() else "已设置"), flush=True)
    webui.KEYS_PROVIDER = keys_ctx
    authn.rotate_recovery()      # 每次启动换新码，5 分钟窗口，只写 /dev/shm、不进容器日志
    ensure_worker()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("listening on %d, IB=%s" % (PORT, IB_DIR), flush=True)
    srv.serve_forever()
