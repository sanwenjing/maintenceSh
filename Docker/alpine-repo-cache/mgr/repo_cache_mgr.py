#!/usr/bin/env python3
"""alpine-repo-cache manager: PID 1 of the container.

- renders /etc/nginx/conf.d/repo.conf from /data/config/settings.json
- runs nginx (daemon off) as a supervised child
- serves the embedded admin API on 127.0.0.1:9090 (exposed by nginx under /_admin/)
- stdlib only (python3 from alpine main)
"""
import hashlib
import hmac
import html
import json
import os
import pwd
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

# ---------------------------------------------------------------- paths / const
CACHE_DIR = os.environ.get("CACHE_DIR", "/data/cache")
CONFIG_DIR = os.environ.get("CONFIG_DIR", "/data/config")
NGINX_MAIN = os.environ.get("NGINX_MAIN", "/etc/nginx/nginx.conf")
NGINX_CONF = os.environ.get("NGINX_CONF", "/etc/nginx/conf.d/repo.conf")
BUILD_FILE = "/etc/repo-cache-build.json"
ADMIN_PORT = int(os.environ.get("ADMIN_PORT", "9090"))
PUBLIC_PORT = int(os.environ.get("PUBLIC_PORT", "8080"))

SETTINGS_FILE = os.path.join(CONFIG_DIR, "settings.json")
AUTH_FILE = os.path.join(CONFIG_DIR, "auth.json")
SESSIONS_FILE = os.path.join(CONFIG_DIR, "sessions.json")
TOKENS_FILE = os.path.join(CONFIG_DIR, "tokens.json")
AUDIT_FILE = os.path.join(CONFIG_DIR, "audit.log")
STATS_FILE = os.path.join(CONFIG_DIR, "stats.json")
STATS_DIR = os.path.join(CACHE_DIR, "stats")
STATS_LOG = os.path.join(STATS_DIR, "access.log")

HEALTH_INTERVAL = int(os.environ.get("HEALTH_INTERVAL", "120"))
HEALTH_TIMEOUT = 4

PBKDF2_ITER = 200000
SESSION_TTL = 12 * 3600
COOKIE_NAME = "rc_session"
RECOVERY_TTL_SEC = 300
RECOVERY_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
TOKEN_PREFIX = "arc_"
KEY_TTL_CHOICES = (30, 90, 180)
KEY_MAX_LIFETIME = 2 * 365 * 86400
LOCK_FAILS = 5
LOCK_BASE = 60
LOCK_MAX = 1800
SAFE_SCOPES = ("read", "manage")

START_TIME = time.time()
BOOT_MONO = time.monotonic()
IS_SHUTTING_DOWN = False

# ---------------------------------------------------------------- state
_state_lock = threading.RLock()
settings = {}            # current in-memory settings (== on-disk)
settings_rev = 0
auth = None              # dict or None
sessions = {}            # sha256hex -> {"expires": epoch}
tokens = []              # list of token dicts
recovery = {"hash": None, "expires_mono": 0.0, "expires_wall": 0.0, "used": True}
rate = {}                # ip -> {"fails": int, "locked_until": float, "lock_sec": int}
nginx_proc = None
nginx_pid_file = "/run/nginx/nginx.pid"

# ---------------------------------------------------------------- small utils


def log(msg):
    ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())
    print("[mgr %s] %s" % (ts, msg), flush=True)


def atomic_write_json(path, obj, mode=0o600):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".tmp.", dir=d)
    try:
        os.fchmod(fd, mode) if hasattr(os, "fchmod") else None
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        os.chmod(path, mode)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def load_json(path, default=None, mode=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data
    except FileNotFoundError:
        return default
    except Exception as e:  # corrupted file: surface loudly
        if mode == "auth":
            log("FATAL: cannot parse %s: %s" % (path, e))
            raise


def read_build_info():
    try:
        with open(BUILD_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"build_id": os.environ.get("BUILD_ID", "dev"), "commit": "unknown", "time": "unknown"}


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())


# ---------------------------------------------------------------- audit
_audit_lock = threading.Lock()


def audit(actor_type, actor_id, caller_ip, action, result, detail=""):
    rec = {
        "ts": now_iso(),
        "actor_type": actor_type,
        "actor_id": actor_id,
        "caller_ip": caller_ip,
        "action": action,
        "result": result,
        "detail": detail[:300],
    }
    line = json.dumps(rec, ensure_ascii=False)
    with _audit_lock:
        try:
            with open(AUDIT_FILE, "a", encoding="utf-8") as f:
                f.write(line + "\n")
                f.flush()
                os.fsync(f.fileno())
        except OSError as e:
            log("audit write failed: %s" % e)


# ---------------------------------------------------------------- settings


def _tpl(cid, label, prefix, upstreams, meta_pattern="", meta_ttl=10, artifact_ttl=0,
         rewrite="none", probe_path="", desc="", snippets=None, enabled_default=True, quota_mb=0):
    return {
        "id": cid, "label": label, "desc": desc, "prefix": prefix,
        "upstreams": list(upstreams), "meta_pattern": meta_pattern,
        "meta_ttl_minutes": meta_ttl, "artifact_ttl_minutes": artifact_ttl,
        "rewrite": rewrite, "quota_mb": quota_mb, "probe_path": probe_path,
        "snippets": list(snippets or []), "enabled_default": enabled_default,
    }


CHANNEL_TEMPLATES = [
    _tpl("alpine", "Alpine Linux", "/alpine/", [
            "https://mirrors.aliyun.com/alpine",
            "https://mirrors.tuna.tsinghua.edu.cn/alpine",
            "https://mirrors.ustc.edu.cn/alpine",
            "https://mirrors.bfsu.edu.cn/alpine",
            "https://mirrors.cloud.tencent.com/alpine",
            "https://dl-cdn.alpinelinux.org/alpine",
         ], meta_pattern=r"APKINDEX\.tar\.gz(\.sig)?$|/Packages(\.gz)?$", meta_ttl=30, artifact_ttl=0,
         probe_path="/v3.23/main/armv7/APKINDEX.tar.gz",
         desc="Alpine apk 仓库（v3.23），支持 armv7 玩客云等设备",
         snippets=[("Alpine apk", "echo \"{BASE}/alpine/v3.23/main\" >> /etc/apk/repositories\necho \"{BASE}/alpine/v3.23/community\" >> /etc/apk/repositories\napk update")]),
    _tpl("kwrt", "KWRT (OpenWrt 25.12)", "/kwrt/", [
            "https://dl.openwrt.ai/releases/25.12",
         ], meta_pattern=r"(^|/)Packages(\.gz|\.sha256|\.sig)?$", meta_ttl=30, artifact_ttl=0,
         probe_path="/packages/arm_cortex-a5_vfpv4/base/Packages",
         desc="KWRT / OpenWrt 25.12 固件与 ipk 按需缓存（Packages 元数据 30 分钟刷新，ipk 永久缓存）",
         snippets=[("opkg feeds（arm_cortex-a5_vfpv4 示例）", "src/gz kwrt_base {BASE}/kwrt/packages/arm_cortex-a5_vfpv4/base\nsrc/gz kwrt_packages {BASE}/kwrt/packages/arm_cortex-a5_vfpv4/packages\nsrc/gz kwrt_luci {BASE}/kwrt/packages/arm_cortex-a5_vfpv4/luci\nsrc/gz kwrt_routing {BASE}/kwrt/packages/arm_cortex-a5_vfpv4/routing\nsrc/gz kwrt_video {BASE}/kwrt/packages/arm_cortex-a5_vfpv4/video\nsrc/gz kwrt_kiddin9 {BASE}/kwrt/packages/arm_cortex-a5_vfpv4/kiddin9")]),
    _tpl("termux", "Termux (Android)", "/termux/", [
            "https://packages.termux.dev/apt/termux-main",
            "https://mirrors.tuna.tsinghua.edu.cn/termux/apt/termux-main",
         ], meta_pattern=r"(InRelease|Release|Packages(\.gz|\.xz)?|APKINDEX\.tar\.gz)$", meta_ttl=30,
         probe_path="/dists/stable/InRelease",
         desc="Android 上 Termux 的软件源", snippets=[]),
    _tpl("debian", "Debian", "/debian/", [
            "https://mirrors.aliyun.com/debian",
            "https://mirrors.tuna.tsinghua.edu.cn/debian",
            "https://mirrors.ustc.edu.cn/debian",
            "https://mirrors.bfsu.edu.cn/debian",
         ], meta_pattern=r"(InRelease|Release|Release\.gpg|Packages(\.gz|\.xz|\.bz2)?|Sources(\.gz|\.xz|\.bz2)?|Contents.*|Translation-.*|by-hash/.*)$",
         meta_ttl=10, probe_path="/dists/bookworm/InRelease",
         desc="Debian apt 源",
         snippets=[("apt sources.list", "deb {BASE}/debian bookworm main contrib non-free non-free-firmware\ndeb {BASE}/debian bookworm-updates main\n# 安全更新走 debian-security 通道\ndeb {BASE}/debian-security bookworm-security main")]),
    _tpl("debian-security", "Debian Security", "/debian-security/", [
            "https://mirrors.aliyun.com/debian-security",
            "https://mirrors.tuna.tsinghua.edu.cn/debian-security",
            "https://mirrors.ustc.edu.cn/debian-security",
            "https://mirrors.bfsu.edu.cn/debian-security",
         ], meta_pattern=r"(InRelease|Release|Packages(\.gz|\.xz|\.bz2)?|Sources(\.gz|\.xz|\.bz2)?|by-hash/.*)$",
         meta_ttl=10, probe_path="/dists/bookworm-security/InRelease",
         desc="Debian 安全更新源", snippets=[]),
    _tpl("ubuntu", "Ubuntu", "/ubuntu/", [
            "https://mirrors.aliyun.com/ubuntu",
            "https://mirrors.tuna.tsinghua.edu.cn/ubuntu",
            "https://mirrors.ustc.edu.cn/ubuntu",
            "https://mirrors.bfsu.edu.cn/ubuntu",
         ], meta_pattern=r"(InRelease|Release|Release\.gpg|Packages(\.gz|\.xz|\.bz2)?|Sources(\.gz|\.xz|\.bz2)?|Contents.*|Translation-.*|by-hash/.*)$",
         meta_ttl=10, probe_path="/dists/noble/InRelease",
         desc="Ubuntu apt 源",
         snippets=[("apt sources.list", "deb {BASE}/ubuntu noble main restricted universe multiverse\ndeb {BASE}/ubuntu noble-updates main restricted universe multiverse\ndeb {BASE}/ubuntu noble-security main restricted universe multiverse")]),
    _tpl("centos", "CentOS / RHEL yum", "/centos/", [
            "https://mirrors.aliyun.com/centos",
            "https://mirrors.tuna.tsinghua.edu.cn/centos",
            "https://mirrors.ustc.edu.cn/centos",
         ], meta_pattern=r"(repodata/|repomd\.xml(\.asc)?$)", meta_ttl=15, probe_path="/",
         desc="CentOS yum 源（旧版本可用 centos-vault 类镜像自行添加）",
         snippets=[("yum repo", "[local-base]\nname=local-centos\nbaseurl={BASE}/centos/$releasever/os/$basearch/\ngpgcheck=0\nenabled=1")]),
    _tpl("epel", "EPEL", "/epel/", [
            "https://mirrors.aliyun.com/epel",
            "https://mirrors.tuna.tsinghua.edu.cn/epel",
            "https://mirrors.ustc.edu.cn/epel",
         ], meta_pattern=r"(repodata/|repomd\.xml(\.asc)?$)", meta_ttl=15, probe_path="/",
         desc="EPEL 扩展包 yum 源",
         snippets=[("yum repo", "[local-epel]\nname=local-epel\nbaseurl={BASE}/epel/$releasever/$basearch/\ngpgcheck=0\nenabled=1")]),
    _tpl("rocky", "Rocky Linux", "/rocky/", [
            "https://mirrors.aliyun.com/rockylinux",
            "https://mirrors.ustc.edu.cn/rocky",
         ], meta_pattern=r"(repodata/|repomd\.xml(\.asc)?$)", meta_ttl=15, probe_path="/",
         desc="Rocky Linux yum 源",
         snippets=[("yum repo", "[local-rocky-base]\nname=local-rocky-base\nbaseurl={BASE}/rocky/$releasever/BaseOS/$basearch/os/\ngpgcheck=0\nenabled=1\n[local-rocky-appstream]\nname=local-rocky-appstream\nbaseurl={BASE}/rocky/$releasever/AppStream/$basearch/os/\ngpgcheck=0\nenabled=1")]),
    _tpl("alma", "AlmaLinux", "/alma/", [
            "https://mirrors.aliyun.com/almalinux",
            "https://mirrors.ustc.edu.cn/almalinux",
         ], meta_pattern=r"(repodata/|repomd\.xml(\.asc)?$)", meta_ttl=15, probe_path="/",
         desc="AlmaLinux yum 源",
         snippets=[("yum repo", "[local-alma-base]\nname=local-alma-base\nbaseurl={BASE}/alma/$releasever/BaseOS/$basearch/os/\ngpgcheck=0\nenabled=1")]),
    _tpl("fedora", "Fedora", "/fedora/", [
            "https://mirrors.aliyun.com/fedora",
            "https://mirrors.tuna.tsinghua.edu.cn/fedora",
            "https://mirrors.ustc.edu.cn/fedora",
         ], meta_pattern=r"(repodata/|repomd\.xml(\.asc)?$)", meta_ttl=15, probe_path="/releases/",
         desc="Fedora dnf/yum 源", snippets=[]),
    _tpl("arch", "Arch Linux", "/arch/", [
            "https://mirrors.aliyun.com/archlinux",
            "https://mirrors.tuna.tsinghua.edu.cn/archlinux",
            "https://mirrors.ustc.edu.cn/archlinux",
         ], meta_pattern=r"(\.db|\.files|\.sig)$", meta_ttl=30, probe_path="/core/os/x86_64/core.db",
         desc="Arch Linux pacman 源",
         snippets=[("pacman.conf", "[local]\nServer = {BASE}/arch/$repo/os/$arch")]),
    _tpl("pypi", "PyPI 索引 (pip)", "/pypi/", [
            "https://pypi.org",
            "https://pypi.tuna.tsinghua.edu.cn",
         ], meta_pattern=r".*", meta_ttl=10, rewrite="pypi", probe_path="/simple/pip/",
         desc="pip simple 索引；页面里的 files.pythonhosted.org 链接会改写指向本地 pypi-packages 通道",
         snippets=[("pip.conf", "[global]\nindex-url = {BASE}/pypi/simple/\ntrusted-host = <镜像站域名>")]),
    _tpl("pypi-packages", "PyPI 安装包", "/pypi-packages/", [
            "https://files.pythonhosted.org",
         ], meta_pattern="", meta_ttl=0, artifact_ttl=0, probe_path="",
         desc="pip 实际下载的 wheel/sdist 文件（被 pypi 通道改写后指向这里）", snippets=[]),
    _tpl("npm", "npm Registry", "/npm/", [
            "https://registry.npmjs.org",
            "https://registry.npmmirror.com",
         ], meta_pattern=r"(?!.*/-/).*$", meta_ttl=5, artifact_ttl=0, rewrite="npm", probe_path="/-/ping",
         desc="npm 包元数据与 tarball；元数据里的 tarball 地址会改写指向本地",
         snippets=[(".npmrc", "registry={BASE}/npm/")]),
    _tpl("maven", "Maven Central", "/maven/", [
            "https://repo1.maven.org/maven2",
            "https://maven.aliyun.com/repository/public",
            "https://mirrors.cloud.tencent.com/nexus/repository/maven-public",
            "https://repo.huaweicloud.com/repository/maven",
         ], meta_pattern=r"(maven-metadata\.xml(\.sha1|\.md5|\.asc)?|archetype-catalog\.xml)$", meta_ttl=15,
         probe_path="/org/apache/commons/commons-lang3/maven-metadata.xml",
         desc="Maven 中央仓库（含阿里云/腾讯/华为镜像）",
         snippets=[("settings.xml mirror", "<mirror>\n  <id>local-maven</id>\n  <mirrorOf>*</mirrorOf>\n  <url>{BASE}/maven/</url>\n</mirror>")]),
    _tpl("google-maven", "Google Maven (Android)", "/google-maven/", [
            "https://dl.google.com/dl/android/maven2",
            "https://maven.aliyun.com/repository/google",
         ], meta_pattern=r"(maven-metadata\.xml(\.sha1|\.md5|\.asc)?|archetype-catalog\.xml)$", meta_ttl=15,
         probe_path="/com/android/tools/build/gradle/maven-metadata.xml",
         desc="Android Gradle 插件与 Google 官方 Android 库",
         snippets=[("build.gradle repositories", "maven { url \"{BASE}/google-maven/\" }")]),
    _tpl("gradle", "Gradle 发行包", "/gradle/", [
            "https://services.gradle.org/distributions",
            "https://mirrors.cloud.tencent.com/gradle",
         ], meta_pattern="", meta_ttl=0, artifact_ttl=0, probe_path="/",
         desc="Gradle distribution zip 缓存",
         snippets=[("gradle-wrapper.properties", "distributionUrl={BASE}/gradle/gradle-8.7-bin.zip")]),
    _tpl("android-sdk", "Android SDK 仓库", "/android-sdk/", [
            "https://dl.google.com/android/repository",
            "https://mirrors.cloud.tencent.com/AndroidSDK",
         ], meta_pattern=r"(repository2.*\.xml|addon2.*\.xml|site\.xml)$", meta_ttl=30,
         probe_path="/repository2-3.xml",
         desc="Android SDK Manager 下载源（repository xml + zip）",
         snippets=[("sdkmanager", "sdkmanager --sdk_root=$ANDROID_HOME \"platforms;android-34\"  # 把 SDK_TEST_BASE_URL 或镜像源指向 {BASE}/android-sdk/")]),
    _tpl("fdroid", "F-Droid (Android)", "/fdroid/", [
            "https://f-droid.org/repo",
            "https://mirrors.tuna.tsinghua.edu.cn/fdroid/repo",
         ], meta_pattern=r"(index-v\d\.json|index\.jar|index\.xml|diff/.*|categories\.json)$", meta_ttl=60,
         probe_path="/index-v2.json",
         desc="F-Droid 安卓应用仓库（客户端把仓库地址换成 {BASE}/fdroid/）", snippets=[]),
    _tpl("go", "Go Module Proxy", "/go/", [
            "https://proxy.golang.org",
            "https://goproxy.cn",
            "https://goproxy.io",
         ], meta_pattern=r"(@v/list|@latest|/latest)$", meta_ttl=10, probe_path="/github.com/pkg/errors/@v/list",
         desc="GOPROXY 与 sumdb 数据",
         snippets=[("go env", "go env -w GOPROXY={BASE}/go,direct")]),
    _tpl("crates", "Rust crates 索引", "/crates/", [
            "https://index.crates.io",
            "https://rsproxy.cn/index",
         ], meta_pattern=r".*", meta_ttl=10, rewrite="cargo-index", probe_path="/config.json",
         desc="Cargo sparse 索引；config.json 里的下载地址会改写指向 crates-dl 通道",
         snippets=[("cargo config.toml", "[source.crates-io]\nreplace-with = \"local\"\n[source.local]\nregistry = \"sparse+{BASE}/crates/\"")]),
    _tpl("crates-dl", "Rust crates 安装包", "/crates-dl/", [
            "https://static.crates.io/crates",
            "https://rsproxy.cn/crates",
         ], meta_pattern="", meta_ttl=0, artifact_ttl=0, probe_path="",
         desc="cargo 实际下载的 .crate 文件", snippets=[]),
    _tpl("conda", "Conda 主渠道", "/conda/", [
            "https://mirrors.tuna.tsinghua.edu.cn/anaconda",
            "https://mirrors.aliyun.com/anaconda",
            "https://mirrors.ustc.edu.cn/anaconda",
         ], meta_pattern=r"(repodata.*)$", meta_ttl=15, probe_path="/pkgs/main/noarch/repodata.json",
         desc="Anaconda 官方渠道镜像（pkgs/main 等）",
         snippets=[("condarc", "channels:\n  - {BASE}/conda/pkgs/main\n  - {BASE}/conda/pkgs/r")]),
    _tpl("conda-forge", "Conda Forge", "/conda-forge/", [
            "https://mirrors.tuna.tsinghua.edu.cn/anaconda/cloud/conda-forge",
            "https://mirrors.ustc.edu.cn/anaconda/cloud/conda-forge",
         ], meta_pattern=r"(repodata.*)$", meta_ttl=15, probe_path="/noarch/repodata.json",
         desc="conda-forge 社区渠道", snippets=[]),
    _tpl("rubygems", "RubyGems", "/rubygems/", [
            "https://rubygems.org",
            "https://mirrors.tuna.tsinghua.edu.cn/rubygems",
            "https://mirrors.ustc.edu.cn/rubygems",
         ], meta_pattern=r"(specs\.4\.8\.gz|latest_specs\.4\.8\.gz|prerelease_specs\.4\.8\.gz|/versions$|/info/|/names$)$",
         meta_ttl=10, probe_path="/specs.4.8.gz",
         desc="Ruby gem 源",
         snippets=[("gem sources", "gem sources --add {BASE}/rubygems/ --remove https://rubygems.org/")]),
    _tpl("nuget", "NuGet", "/nuget/", [
            "https://nuget.azure.cn",
            "https://api.nuget.org",
         ], meta_pattern=r"\.json$", meta_ttl=5, rewrite="nuget", probe_path="/v3/index.json",
         desc="NuGet v3 源；索引里的 api.nuget.org 地址会改写指向本地",
         snippets=[("dotnet nuget", "dotnet nuget add source {BASE}/nuget/v3/index.json -n local")]),
    _tpl("docker", "Docker Registry（实验）", "/docker/", [
            "https://registry-1.docker.io",
         ], meta_pattern="", meta_ttl=0, artifact_ttl=0, probe_path="", enabled_default=False,
         desc="实验性：仅适合免认证或可匿名拉取的 registry，Docker Hub 的 token 交换尚未完整支持",
         snippets=[]),
]

REWRITE_PREFIX = {
    "pypi": "/pypi/",
    "npm": "/npm/",
    "cargo-index": "/crates/",
    "nuget": "/nuget/",
}

# sub_filter rules applied only to metadata responses of channels with a rewrite preset
REWRITES = {
    "pypi": ("text/html text/plain", [("https://files.pythonhosted.org", "$scheme://$http_host/pypi-packages")]),
    "npm": ("application/json text/plain", [("https://registry.npmjs.org", "$scheme://$http_host/npm")]),
    "cargo-index": ("application/json", [("https://static.crates.io/crates", "$scheme://$http_host/crates-dl")]),
    "nuget": ("application/json", [("https://api.nuget.org", "$scheme://$http_host/nuget"), ("https://nuget.azure.cn", "$scheme://$http_host/nuget")]),
}


def build_default_settings():
    channels = []
    for t in CHANNEL_TEMPLATES:
        ch = dict(t)
        ch.pop("desc", None)
        ch.pop("snippets", None)
        ch.pop("enabled_default", None)
        ch["enabled"] = bool(t.get("enabled_default", True))
        channels.append(ch)
    return {"schema": 3, "cache": {"max_size_mb": 30720, "inactive_days": 0}, "channels": channels}


DEFAULT_SETTINGS = build_default_settings()

CH_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
PREFIX_RE = re.compile(r"^/[A-Za-z0-9._/-]{1,80}/$")
UP_URL_RE = re.compile(r"^(https?)://([A-Za-z0-9.\-]+(?::\d{1,5})?)(/[A-Za-z0-9._~@%+\-/]*)?$")
TTL_MAX = 5256000   # 10 years in minutes; 0 means permanent
PERMANENT_D = "36500d"


def _normalize_upstream(s):
    if not isinstance(s, str):
        return None, "upstream must be a string"
    u = s.strip()
    if len(u) > 300:
        return None, "upstream url too long"
    m = UP_URL_RE.fullmatch(u)
    if not m:
        return None, "upstream must be http(s)://host[:port][/basepath] without query or fragment: %r" % (u,)
    scheme, host, path = m.group(1), m.group(2), (m.group(3) or "")
    if ".." in path or "//" in path:
        return None, "upstream path invalid: %r" % (u,)
    path = path.rstrip("/")
    return "%s://%s%s" % (scheme, host, path), None


def validate_settings(s):
    """Return (normalized, None) or (None, error message). Accepts legacy v1 settings."""
    if not isinstance(s, dict):
        return None, "settings must be an object"
    if "channels" not in s and ("upstream" in s or "whitelist" in s):
        s = _migrate_v1(s)
    c = s.get("cache")
    if not isinstance(c, dict):
        return None, "cache must be an object"
    out = {"schema": 3, "cache": {}, "channels": []}
    for k, (lo, hi) in (("max_size_mb", (100, 204800)), ("inactive_days", (0, 36500))):
        v = c.get(k)
        if isinstance(v, bool) or not isinstance(v, int):
            return None, "cache.%s must be an integer" % k
        if v < lo or v > hi:
            return None, "cache.%s must be in [%d, %d]" % (k, lo, hi)
        out["cache"][k] = v
    chs = s.get("channels")
    if not isinstance(chs, list) or len(chs) > 48:
        return None, "channels must be a list of at most 48 entries"
    ids, prefixes = set(), []
    for i, ch in enumerate(chs):
        if not isinstance(ch, dict):
            return None, "channels[%d] must be an object" % i
        cid = ch.get("id")
        if not isinstance(cid, str) or not CH_ID_RE.fullmatch(cid):
            return None, "channels[%d].id must match [a-z0-9][a-z0-9_-]{0,31}" % i
        if cid in ids:
            return None, "duplicate channel id: %s" % cid
        ids.add(cid)
        label = ch.get("label", cid)
        if not isinstance(label, str) or not (1 <= len(label) <= 64):
            return None, "channel %s: label must be 1..64 chars" % cid
        if not isinstance(ch.get("enabled", True), bool):
            return None, "channel %s: enabled must be boolean" % cid
        prefix = ch.get("prefix")
        if not isinstance(prefix, str) or not PREFIX_RE.fullmatch(prefix) or "//" in prefix \
                or ".." in prefix or prefix.startswith("/_admin") or prefix == "/healthz/":
            return None, "channel %s: prefix must look like /name/ (allowed A-Za-z0-9._-)" % cid
        for p2 in prefixes:
            if prefix.startswith(p2) or p2.startswith(prefix):
                return None, "channel %s: prefix %s overlaps with %s" % (cid, prefix, p2)
        prefixes.append(prefix)
        ups = ch.get("upstreams")
        if not isinstance(ups, list) or not (1 <= len(ups) <= 16):
            return None, "channel %s: upstreams must be a list of 1..16 URLs" % cid
        norm_ups = []
        for u in ups:
            nu, err = _normalize_upstream(u)
            if err:
                return None, "channel %s: %s" % (cid, err)
            if nu not in norm_ups:
                norm_ups.append(nu)
        mp = ch.get("meta_pattern", "")
        if not isinstance(mp, str) or len(mp) > 400 or '"' in mp or "\n" in mp:
            return None, "channel %s: meta_pattern must be a single-line regex without double quotes" % cid
        if mp:
            try:
                re.compile(mp)
            except re.error as e:
                return None, "channel %s: meta_pattern regex invalid: %s" % (cid, e)
        ttl = {}
        for k in ("meta_ttl_minutes", "artifact_ttl_minutes"):
            v = ch.get(k, 0)
            if isinstance(v, bool) or not isinstance(v, int) or v < 0 or v > TTL_MAX:
                return None, "channel %s: %s must be an integer in [0, %d] (0 = permanent)" % (cid, k, TTL_MAX)
            ttl[k] = v
        rw = ch.get("rewrite", "none")
        if rw not in ("none",) + tuple(REWRITE_PREFIX.keys()):
            return None, "channel %s: rewrite must be one of none/%s" % (cid, "/".join(REWRITE_PREFIX.keys()))
        if rw != "none" and prefix != REWRITE_PREFIX[rw]:
            return None, "channel %s: rewrite=%s requires prefix %s" % (cid, rw, REWRITE_PREFIX[rw])
        q = ch.get("quota_mb", 0)
        if isinstance(q, bool) or not isinstance(q, int) or q < 0 or q > 204800:
            return None, "channel %s: quota_mb must be in [0, 204800]" % cid
        pp = ch.get("probe_path", "")
        if not isinstance(pp, str) or len(pp) > 300 or (pp and (not pp.startswith("/") or not re.fullmatch(r"/[A-Za-z0-9._~@%+\-/]*", pp))):
            return None, "channel %s: probe_path must be empty or start with / (safe path chars only)" % cid
        out["channels"].append({
            "id": cid, "label": label, "enabled": bool(ch.get("enabled", True)),
            "prefix": prefix, "upstreams": norm_ups, "meta_pattern": mp,
            "meta_ttl_minutes": ttl["meta_ttl_minutes"],
            "artifact_ttl_minutes": ttl["artifact_ttl_minutes"],
            "rewrite": rw, "quota_mb": q, "probe_path": pp,
        })
    return out, None


def _migrate_v1(old):
    cache = old.get("cache") or {}
    base = "https://mirrors.aliyun.com"
    up = old.get("upstream") or base
    if isinstance(up, str) and up.rstrip("/") in ("https://mirrors.aliyun.com", "http://mirrors.aliyun.com"):
        up = up.rstrip("/") + "/alpine"
    meta_ttl = int(cache.get("index_ttl_minutes", 30))
    art_min = int(cache.get("apk_ttl_days", 3650)) * 1440
    art_min = min(art_min, TTL_MAX) if art_min > 0 else 0
    if art_min >= TTL_MAX:
        art_min = 0
    ups = [up]
    for u in ["https://mirrors.tuna.tsinghua.edu.cn/alpine", "https://mirrors.ustc.edu.cn/alpine",
              "https://mirrors.bfsu.edu.cn/alpine", "https://mirrors.cloud.tencent.com/alpine",
              "https://dl-cdn.alpinelinux.org/alpine"]:
        if u not in ups:
            ups.append(u)
    return {
        "schema": 3,
        "cache": {"max_size_mb": int(cache.get("max_size_mb", 30720)),
                  "inactive_days": int(cache.get("inactive_days", 30))},
        "channels": [{
            "id": "alpine", "label": "Alpine Linux", "enabled": True, "prefix": "/alpine/",
            "upstreams": ups, "meta_pattern": r"APKINDEX\.tar\.gz(\.sig)?$|/Packages(\.gz)?$",
            "meta_ttl_minutes": meta_ttl, "artifact_ttl_minutes": art_min,
            "rewrite": "none", "quota_mb": 0, "probe_path": "/v3.23/main/armv7/APKINDEX.tar.gz",
        }],
    }


def _ch_dir(cid):
    return os.path.join(CACHE_DIR, "ch_" + cid)


def _zone_name(cid):
    return "rc_" + re.sub(r"[^A-Za-z0-9_]", "_", cid)


def _dur(minutes):
    return PERMANENT_D if minutes == 0 else "%dm" % minutes


def _rx_escape_prefix(prefix):
    return prefix.replace(".", "\\.")


# ---------------------------------------------------------------- upstream health state

_health_lock = threading.Lock()
_health = {}   # "cid|url" -> {ok,latency_ms,last_check,last_ok,fails,ok_total,fail_total,detail}


def health_probe_target(channel, url):
    pp = channel.get("probe_path") or ""
    if not pp:
        return None
    return url.rstrip("/") + pp


def _probe_one(channel, url, timeout=HEALTH_TIMEOUT):
    import ssl
    import urllib.request
    import urllib.error
    target = health_probe_target(channel, url)
    t0 = time.time()
    try:
        req = urllib.request.Request(target, headers={
            "User-Agent": "repo-cache-health/1.0", "Range": "bytes=0-127", "Accept": "*/*"})
        ctx = ssl.create_default_context()
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            r.read(256)
            code = r.status
        ms = int((time.time() - t0) * 1000)
        return True, ms, "HTTP %d" % code
    except urllib.error.HTTPError as e:
        ms = int((time.time() - t0) * 1000)
        return False, ms, "HTTP %d" % e.code
    except Exception as e:
        ms = int((time.time() - t0) * 1000)
        return False, ms, ("%s: %s" % (type(e).__name__, e))[:160]


def record_probe(channel_id, url, ok, ms, detail):
    key = channel_id + "|" + url
    now = int(time.time())
    with _health_lock:
        h = _health.get(key)
        if h is None:
            h = {"ok": True, "latency_ms": 0, "last_check": 0, "last_ok": 0, "fails": 0,
                 "ok_total": 0, "fail_total": 0, "detail": ""}
            _health[key] = h
        was_ok = h.get("ok", True)
        h["last_check"] = now
        h["latency_ms"] = ms
        h["detail"] = detail
        if ok:
            h["ok"] = True
            h["fails"] = 0
            h["last_ok"] = now
            h["ok_total"] += 1
        else:
            h["ok"] = False
            h["fails"] += 1
            h["fail_total"] += 1
    changed = (was_ok != bool(ok))
    if changed:
        log("upstream health %s %s -> %s (%s, %dms)" % (channel_id, url, "UP" if ok else "DOWN", detail, ms))
    return changed


def _ordered_upstreams(ch):
    ups = list(ch.get("upstreams") or [])
    good, bad = [], []
    with _health_lock:
        for u in ups:
            h = _health.get(ch["id"] + "|" + u)
            if h is None or h.get("ok", True):
                good.append(u)
            else:
                bad.append(u)
    return good + bad


def health_probe_channels(channel_ids=None):
    import concurrent.futures
    targets = []
    with _state_lock:
        chs = [dict(ch) for ch in settings.get("channels", []) if ch.get("enabled")]
    for ch in chs:
        if channel_ids is not None and ch["id"] not in channel_ids:
            continue
        for u in ch["upstreams"]:
            if health_probe_target(ch, u):
                targets.append((ch, u))
    results = []
    changed = False
    if targets:
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
            futs = {ex.submit(_probe_one, ch, u): (ch, u) for ch, u in targets}
            for fut in concurrent.futures.as_completed(futs):
                ch, u = futs[fut]
                ok, ms, detail = fut.result()
                if record_probe(ch["id"], u, ok, ms, detail):
                    changed = True
                results.append({"channel": ch["id"], "upstream": u, "ok": ok,
                                "latency_ms": ms, "detail": detail})
    return changed, results


def build_health_payload():
    out = []
    with _health_lock:
        snap = {k: dict(v) for k, v in _health.items()}
    for ch in settings.get("channels", []):
        for u in ch["upstreams"]:
            h = snap.get(ch["id"] + "|" + u)
            if h is None:
                h = {"ok": True, "latency_ms": 0, "last_check": 0, "last_ok": 0, "fails": 0,
                     "ok_total": 0, "fail_total": 0, "detail": "not probed yet", "unknown": True}
            d = dict(h)
            d["channel"] = ch["id"]
            d["upstream"] = u
            out.append(d)
    return {"interval_sec": HEALTH_INTERVAL, "items": out}


def health_snapshot():
    detail = {
        "build": read_build_info(),
        "uptime_sec": int(time.time() - START_TIME),
        "nginx_running": nginx_proc is not None and nginx_proc.poll() is None,
        "auth_initialized": auth is not None,
        "channels_enabled": sum(1 for ch in settings.get("channels", []) if ch.get("enabled")),
    }
    ok = detail["nginx_running"] and os.path.isdir(CACHE_DIR) and os.access(CACHE_DIR, os.W_OK)
    if not ok:
        detail["status"] = "unhealthy"
    return ok, detail


# ---------------------------------------------------------------- nginx config rendering

def _kwrt_template_channel():
    t = next(x for x in CHANNEL_TEMPLATES if x["id"] == "kwrt")
    ch = dict(t)
    ch.pop("desc", None)
    ch.pop("snippets", None)
    ch.pop("enabled_default", None)
    ch["enabled"] = True
    return ch


def _migrate_v3_kwrt(raw, norm):
    """One-time upgrade: add the built-in kwrt channel to pre-v3 settings."""
    if isinstance(raw, dict) and isinstance(raw.get("schema"), int) and raw["schema"] >= 3:
        return norm, False
    if any(ch.get("id") == "kwrt" or ch.get("prefix", "").startswith("/kwrt/") or "/kwrt/".startswith(ch.get("prefix", ""))
           for ch in norm["channels"]):
        return norm, False
    norm["channels"].append(_kwrt_template_channel())
    return norm, True


def _write_index_page(s):
    rows = []
    for ch in s.get("channels", []):
        if not ch.get("enabled"):
            continue
        prefix = html.escape(ch["prefix"], quote=True)
        label = html.escape(ch.get("label") or ch["id"])
        cid = html.escape(ch["id"])
        rows.append('<li><a href="%s">%s</a><span class="p">%s</span><span class="c">%s</span></li>' % (prefix, label, prefix, cid))
    body = "\n".join(rows) or '<li class="empty">当前没有启用任何通道</li>'
    page = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>仓库缓存站</title>
<style>
:root{color-scheme:dark}body{margin:0;background:#060a17;color:#e8eeff;font:14px/1.6 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:760px;margin:8vh auto;padding:0 20px}h1{font-size:28px;margin:0 0 6px;letter-spacing:.02em}
p.sub{color:#8ea0c9;margin:0 0 22px}.card{border:1px solid rgba(130,150,220,.18);background:rgba(15,23,45,.72);border-radius:16px;padding:18px 20px}
ul{list-style:none;margin:0;padding:0}li{display:flex;align-items:center;gap:12px;padding:10px 0;border-bottom:1px solid rgba(130,150,220,.1)}li:last-child{border-bottom:0}
a{color:#22d3ee;text-decoration:none;font-weight:600}a:hover{text-decoration:underline}.p{color:#8ea0c9;font-family:ui-monospace,monospace;font-size:12.5px}.c{margin-left:auto;color:#8ea0c9;font-family:ui-monospace,monospace;font-size:12px}
.foot{margin-top:16px;color:#8ea0c9;font-size:12.5px}.foot a{font-weight:400}
</style></head><body><main>
<h1>仓库缓存站</h1><p class="sub">通用包管理器按需缓存 · REPO-CACHE</p>
<div class="card"><ul>
%s
</ul></div>
<p class="foot">按通道前缀访问对应仓库，未启用的路径返回 404。管理后台：<a href="/_admin/">/_admin/</a></p>
</main></body></html>
""" % body
    path = os.path.join(CACHE_DIR, "index.html")
    fd, tmp = tempfile.mkstemp(prefix=".index.html.tmp.", dir=CACHE_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(page)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def render_nginx_conf(s):
    c = s["cache"]
    inactive = PERMANENT_D if c["inactive_days"] == 0 else "%dd" % c["inactive_days"]
    enabled = [ch for ch in s["channels"] if ch["enabled"]]
    lines = []
    A = lines.append
    A("# generated by repo-cache mgr at boot / settings change; do not edit by hand")
    A('log_format rc_stats escape=json \'{"t":"$time_iso8601","u":"$rc_orig_uri","s":$status,'
      '"b":$body_bytes_sent,"c":"$upstream_cache_status","a":"$upstream_addr","rt":$request_time}\';')
    for ch in enabled:
        quota = ch["quota_mb"] or c["max_size_mb"]
        A("proxy_cache_path %s levels=1:2 keys_zone=%s:16m max_size=%dm inactive=%s use_temp_path=off;"
          % (_ch_dir(ch["id"]), _zone_name(ch["id"]), quota, inactive))
    A("")
    A("server {")
    A("    listen %d default_server;" % PUBLIC_PORT)
    A("    server_name _;")
    A("    set $rc_orig_uri $uri;")
    A("    client_max_body_size 1m;")
    A("    access_log /dev/stdout;")
    A("    access_log %s rc_stats buffer=32k flush=5s;" % STATS_LOG)
    A("")
    A("    location = / {")
    A("        root %s;" % CACHE_DIR)
    A("        default_type text/html;")
    A("        try_files /index.html =404;")
    A("        add_header Cache-Control \"no-store\";")
    A("    }")
    A("")
    A("    location = /healthz {")
    A("        access_log /dev/stdout;")
    A("        proxy_pass http://127.0.0.1:%d/healthz;" % ADMIN_PORT)
    A("        proxy_set_header Host $host;")
    A("        proxy_set_header X-Real-IP $remote_addr;")
    A("    }")
    A("")
    A("    location ^~ /_admin/ {")
    A("        access_log /dev/stdout;")
    A("        proxy_pass http://127.0.0.1:%d;" % ADMIN_PORT)
    A("        proxy_set_header Host $host;")
    A("        proxy_set_header X-Real-IP $remote_addr;")
    A("        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;")
    A("        proxy_read_timeout 60s;")
    A("    }")
    A("")

    for ch in enabled:
        rid = _zone_name(ch["id"])[3:]
        pre = _rx_escape_prefix(ch["prefix"])
        if ch["meta_pattern"]:
            A("    # channel %s (%s) metadata" % (ch["id"], ch["prefix"]))
            if "(?!" in ch["meta_pattern"]:
                rx = "^%s(?:%s)" % (pre, ch["meta_pattern"])
            else:
                rx = "^%s(?:.*(?:%s))" % (pre, ch["meta_pattern"])
            A('    location ~ "%s" {' % rx)
            A("        try_files $uri @__rc_%s_meta_0;" % rid)
            A("    }")
        A("    # channel %s (%s) artifacts" % (ch["id"], ch["prefix"]))
        A('    location ~ "^%s" {' % pre)
        A("        try_files $uri @__rc_%s_art_0;" % rid)
        A("    }")
        A("")

    for ch in enabled:
        rid = _zone_name(ch["id"])[3:]
        ups = _ordered_upstreams(ch)
        classes = []
        if ch["meta_pattern"]:
            classes.append(("meta", ch["meta_ttl_minutes"]))
        classes.append(("art", ch["artifact_ttl_minutes"]))
        for cls, ttl_min in classes:
            prev_base = ""
            for j, up in enumerate(ups):
                u = urlparse(up)
                host = u.netloc
                hostname = u.hostname or host
                base_path = (u.path or "").rstrip("/")
                target = base_path + "/$1"
                if j == 0:
                    rw_pat = "^" + _rx_escape_prefix(ch["prefix"]) + "(.*)$"
                elif prev_base:
                    rw_pat = "^" + re.escape(prev_base) + "/(.*)$"
                else:
                    rw_pat = "^/(.*)$"
                prev_base = base_path
                nxt = None
                if j + 1 < len(ups):
                    nxt = "@__rc_%s_%s_%d" % (rid, cls, j + 1)
                A("    location @__rc_%s_%s_%d {" % (rid, cls, j))
                A('        rewrite "%s" "%s" break;' % (rw_pat, target))
                A("        proxy_pass %s://%s;" % (u.scheme, host))
                if u.scheme == "https":
                    A("        proxy_ssl_server_name on;")
                    A("        proxy_ssl_name %s;" % hostname)
                A("        proxy_http_version 1.1;")
                A("        proxy_set_header Host %s;" % host)
                A('        proxy_set_header Connection "";')
                A("        proxy_set_header X-Real-IP $remote_addr;")
                if cls == "meta" and ch["rewrite"] != "none":
                    A('        proxy_set_header Accept-Encoding "";')
                A("        proxy_connect_timeout 3s;")
                A("        proxy_read_timeout 300s;")
                A("        proxy_send_timeout 60s;")
                A("        proxy_cache %s;" % _zone_name(ch["id"]))
                A('        proxy_cache_key "$rc_orig_uri";')
                A("        proxy_cache_valid 200 %s;" % _dur(ttl_min))
                A("        proxy_ignore_headers Cache-Control Expires Set-Cookie Vary;")
                A("        proxy_cache_lock on;")
                A("        proxy_cache_lock_timeout 60s;")
                A("        proxy_cache_use_stale error timeout updating http_500 http_502 http_503 http_504;")
                A("        proxy_cache_background_update on;")
                A("        proxy_hide_header Cache-Control;")
                A("        add_header X-Cache-Status $upstream_cache_status always;")
                if cls == "meta" and ch["rewrite"] != "none":
                    types, rules = REWRITES[ch["rewrite"]]
                    A("        sub_filter_types application/json application/octet-stream application/xml text/plain;")
                    A("        sub_filter_once off;")
                    for frm, to in rules:
                        A("        sub_filter '%s' '%s';" % (frm, to))
                if nxt:
                    A("        proxy_intercept_errors on;")
                    A("        error_page 500 502 503 504 404 = %s;" % nxt)
                A("    }")
                A("")

    A("    location / {")
    A("        return 404;")
    A("    }")
    A("}")
    A("")
    return "\n".join(lines)


def nginx_test():
    p = subprocess.run(["nginx", "-t", "-c", NGINX_MAIN], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return p.returncode == 0, p.stdout.strip()


def nginx_reload():
    p = subprocess.run(["nginx", "-s", "reload", "-c", NGINX_MAIN], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return p.returncode == 0, p.stdout.strip()


def reload_for_health():
    """Re-render + reload nginx when health-based upstream ordering changed."""
    global settings
    with _state_lock:
        try:
            new_conf = render_nginx_conf(settings)
        except Exception as e:
            log("render for health failed: %r" % e)
            return
        old = None
        if os.path.exists(NGINX_CONF):
            try:
                with open(NGINX_CONF, "r", encoding="utf-8") as f:
                    old = f.read()
            except OSError:
                old = None
        if old == new_conf:
            return
        try:
            with open(NGINX_CONF, "w", encoding="utf-8") as f:
                f.write(new_conf)
            ok, out = nginx_test()
            if not ok:
                if old is not None:
                    with open(NGINX_CONF, "w", encoding="utf-8") as f:
                        f.write(old)
                log("health reload skipped, nginx -t failed: %s" % out[-300:])
                return
            if nginx_proc is not None and nginx_proc.poll() is None:
                nginx_reload()
                log("nginx reloaded after upstream health change")
        except Exception as e:
            log("health reload failed: %r" % e)


def health_loop():
    time.sleep(6)
    while not IS_SHUTTING_DOWN:
        try:
            changed, _ = health_probe_channels()
            if changed and not IS_SHUTTING_DOWN:
                reload_for_health()
        except Exception as e:
            log("health loop error: %r" % e)
        slept = 0
        while slept < HEALTH_INTERVAL and not IS_SHUTTING_DOWN:
            time.sleep(1)
            slept += 1


def apply_settings(candidate):
    """Validate + render + test + reload; rollback file on any failure."""
    global settings, settings_rev
    norm, err = validate_settings(candidate)
    if err:
        return None, ("invalid_settings", err)
    with _state_lock:
        old_conf = None
        if os.path.exists(NGINX_CONF):
            with open(NGINX_CONF, "r", encoding="utf-8") as f:
                old_conf = f.read()
        new_conf = render_nginx_conf(norm)
        try:
            with open(NGINX_CONF, "w", encoding="utf-8") as f:
                f.write(new_conf)
            ok, out = nginx_test()
            if not ok:
                if old_conf is not None:
                    with open(NGINX_CONF, "w", encoding="utf-8") as f:
                        f.write(old_conf)
                return None, ("nginx_config_invalid", out[-500:])
            atomic_write_json(SETTINGS_FILE, norm, 0o644)
            settings = norm
            settings_rev += 1
            try:
                _write_index_page(norm)
            except OSError as e:
                log("index page write failed: %s" % e)
            ensure_cache_dirs()
            if nginx_proc is not None and nginx_proc.poll() is None:
                rok, rout = nginx_reload()
                if not rok:
                    log("nginx reload failed: %s" % rout)
            return norm, None
        except Exception as e:
            if old_conf is not None:
                try:
                    with open(NGINX_CONF, "w", encoding="utf-8") as f:
                        f.write(old_conf)
                except OSError:
                    pass
            return None, ("apply_failed", str(e))


# ---------------------------------------------------------------- auth helpers


def hash_password(pw, salt_hex=None, iters=PBKDF2_ITER):
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, iters)
    return "pbkdf2$%d$%s$%s" % (iters, salt.hex(), dk.hex())


def verify_password(pw, stored):
    try:
        algo, it_s, salt_hex, hash_hex = stored.split("$")
        if algo != "pbkdf2":
            return False
        iters = int(it_s)
    except Exception:
        return False
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), bytes.fromhex(salt_hex), iters)
    return hmac.compare_digest(dk.hex(), hash_hex)


def sha256_hex(s):
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def save_sessions():
    atomic_write_json(SESSIONS_FILE, {"sessions": sessions}, 0o600)


def save_tokens():
    atomic_write_json(TOKENS_FILE, {"tokens": tokens}, 0o600)


def hash_recovery(code):
    norm = re.sub(r"[^A-Z0-9]", "", code.upper())
    return hashlib.sha256(("recovery:" + norm).encode()).hexdigest()


def new_recovery_code():
    raw = "".join(secrets.choice(RECOVERY_ALPHABET) for _ in range(16))
    return "-".join(raw[i:i + 4] for i in range(0, 16, 4))


def token_status(t, now=None):
    now = now or time.time()
    if t.get("revoked_at"):
        return "revoked"
    if now >= t["expires"]:
        return "expired"
    return "active"


def find_token_by_secret(secret):
    h = sha256_hex(secret)
    for t in tokens:
        if hmac.compare_digest(t["hash"], h):
            return t
    return None


# ---------------------------------------------------------------- rate limit


def rate_check(ip):
    now = time.time()
    r = rate.get(ip)
    if not r:
        return None
    if r["locked_until"] > now:
        return int(r["locked_until"] - now) + 1
    return None


def rate_fail(ip):
    now = time.time()
    r = rate.setdefault(ip, {"fails": 0, "locked_until": 0.0, "lock_sec": 0})
    r["fails"] += 1
    if r["fails"] >= LOCK_FAILS:
        n = r["fails"] - LOCK_FAILS
        sec = min(LOCK_BASE * (2 ** n), LOCK_MAX)
        r["lock_sec"] = sec
        r["locked_until"] = now + sec


def rate_reset(ip):
    rate.pop(ip, None)


# ---------------------------------------------------------------- HTTP handler

JSON_CT = "application/json; charset=utf-8"
MAX_BODY = 64 * 1024


class ApiError(Exception):
    def __init__(self, status, code, message, extra=None):
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra or {}


class Handler(BaseHTTPRequestHandler):
    server_version = "repo-cache-admin/1"
    protocol_version = "HTTP/1.1"

    # -------- plumbing
    def log_message(self, fmt, *args):
        log("api %s" % (fmt % args))

    def _read_body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n > MAX_BODY:
            raise ApiError(413, "body_too_large", "request body too large")
        if n <= 0:
            return {}
        raw = self.rfile.read(n)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            raise ApiError(400, "bad_json", "body is not valid JSON")
        if not isinstance(data, dict):
            raise ApiError(400, "bad_json", "body must be a JSON object")
        return data

    def _send(self, status, body, ctype=JSON_CT, headers=None):
        if isinstance(body, (dict, list)):
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            raw = body.encode("utf-8")
        else:
            raw = body
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _ok(self, data, headers=None):
        self._send(200, {"ok": True, "data": data}, headers=headers)

    def _err(self, status, code, message, extra=None):
        e = {"code": code, "message": message}
        if extra:
            e.update(extra)
        self._send(status, {"ok": False, "error": e})

    def caller_ip(self):
        # nginx overwrites X-Real-IP with $remote_addr; only trust it from loopback
        peer = self.client_address[0] if self.client_address else ""
        if peer in ("127.0.0.1", "::1"):
            return self.headers.get("X-Real-IP") or peer
        return peer

    def has_valid_session(self):
        c = self.headers.get("Cookie") or ""
        for part in c.split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE_NAME and v:
                s = sessions.get(sha256_hex(v))
                if s and s["expires"] > time.time():
                    return v, s
        return None, None

    def csrf_ok(self):
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        origin = self.headers.get("Origin")
        referer = self.headers.get("Referer")
        src = origin or referer
        if src:
            try:
                u = urlparse(src)
                return (u.hostname or "").lower() == host
            except Exception:
                return False
        return (self.headers.get("X-Requested-With") or "") == "repo-cache-admin"

    def require_auth(self, need_manage=False, allow_cookie=True):
        """Returns (actor_type, actor_id, via_cookie). Raises ApiError."""
        ip = self.caller_ip()
        ah = self.headers.get("Authorization") or ""
        if ah.startswith("Bearer "):
            secret = ah[7:].strip()
            t = find_token_by_secret(secret) if secret else None
            if not t:
                raise ApiError(401, "bad_token", "unknown token")
            st = token_status(t)
            if st == "revoked":
                raise ApiError(401, "token_revoked", "token revoked")
            if st == "expired":
                raise ApiError(401, "token_expired", "token expired")
            if need_manage and "manage" not in t.get("scopes", []):
                raise ApiError(403, "insufficient_scope", "token lacks manage scope")
            t["last_used"] = int(time.time())
            save_tokens()
            return "key", t["id"], False
        if not allow_cookie:
            raise ApiError(401, "unauthorized", "authentication required")
        cookie_val, s = self.has_valid_session()
        if not cookie_val:
            raise ApiError(401, "unauthorized", "authentication required")
        if self.command not in ("GET", "HEAD"):
            if not self.csrf_ok():
                raise ApiError(403, "csrf_rejected", "Origin/Referer host mismatch")
        # sliding expiry
        s["expires"] = time.time() + SESSION_TTL
        save_sessions()
        return "human", "admin", True

    # -------- dispatch
    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def _dispatch(self, method):
        try:
            self._route(method)
        except ApiError as e:
            self._err(e.status, e.code, e.message, e.extra)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            import traceback
            log("unhandled error on %s %s: %r\n%s" % (method, self.path, e, traceback.format_exc()))
            try:
                self._err(500, "internal_error", "internal server error")
            except Exception:
                pass

    def _route(self, method):
        path = urlparse(self.path).path
        ip = self.caller_ip()

        # health (no auth)
        if path == "/healthz":
            if method != "GET":
                raise ApiError(405, "method_not_allowed", "GET only")
            ok, detail = health_snapshot()
            self._send(200 if ok else 503, {"ok": ok, **detail})
            return

        # ---- pages
        if path == "/_admin":
            self._send(302, "", headers={"Location": "/_admin/"})
            return
        if path == "/_admin/":
            self._page_root()
            return
        if path == "/_admin/recover":
            self._page_recover()
            return

        if not path.startswith("/_admin/api/v1/"):
            raise ApiError(404, "not_found", "no such route")
        sub = path[len("/_admin/api/v1/"):]

        # ---- unauthenticated endpoints
        if sub == "setup" and method == "POST":
            return self.api_setup(ip)
        if sub == "sessions" and method == "POST":
            return self.api_login(ip)
        if sub == "sessions" and method == "DELETE":
            return self.api_logout(ip)
        if sub == "recover" and method == "POST":
            return self.api_recover(ip)

        # ---- authenticated endpoints
        if sub == "password" and method == "POST":
            return self.api_change_password(ip)
        if sub == "settings":
            if method == "GET":
                self.require_auth(need_manage=False)
                self._ok({"settings": settings, "rev": settings_rev})
                return
            if method == "PUT":
                actor = self.require_auth(need_manage=True)
                return self.api_put_settings(ip, actor)
            raise ApiError(405, "method_not_allowed", "GET or PUT")
        if sub == "status" and method == "GET":
            self.require_auth(need_manage=False)
            return self.api_status(ip)
        if sub == "stats" and method == "GET":
            self.require_auth(need_manage=False)
            _scan_stats_log()
            self._ok(build_stats_payload())
            return
        if sub == "catalog" and method == "GET":
            self.require_auth(need_manage=False)
            self._ok({"templates": CHANNEL_TEMPLATES})
            return
        if sub == "upstreams/health" and method == "GET":
            self.require_auth(need_manage=False)
            self._ok(build_health_payload())
            return
        if sub == "upstreams/probe" and method == "POST":
            self.require_auth(need_manage=False)
            body = self._read_body()
            cid = body.get("channel")
            if cid is not None and not any(c["id"] == cid for c in settings.get("channels", [])):
                raise ApiError(404, "channel_not_found", "no such channel")
            changed, results = health_probe_channels([cid] if cid else None)
            if changed:
                threading.Thread(target=reload_for_health, daemon=True).start()
            results.sort(key=lambda r: (r["channel"], r["upstream"]))
            self._ok({"changed": changed, "results": results})
            return
        if sub == "audit" and method == "GET":
            self.require_auth(need_manage=True)
            return self.api_audit()
        if sub == "cache/purge" and method == "POST":
            actor = self.require_auth(need_manage=True)
            return self.api_purge(ip, actor)
        if sub == "tokens":
            if method == "GET":
                self.require_auth(need_manage=True)
                return self.api_token_list()
            if method == "POST":
                actor = self.require_auth(need_manage=True)
                return self.api_token_create(ip, actor)
            raise ApiError(405, "method_not_allowed", "GET or POST")
        if sub.startswith("tokens/"):
            actor = self.require_auth(need_manage=True)
            rest = sub[len("tokens/"):]
            parts = rest.split("/")
            tid = parts[0]
            if len(parts) == 2 and parts[1] == "revoke" and method == "POST":
                return self.api_token_revoke(ip, actor, tid)
            if len(parts) == 2 and parts[1] == "extend" and method == "POST":
                return self.api_token_extend(ip, actor, tid)
            if len(parts) == 1 and method == "DELETE":
                return self.api_token_delete(ip, actor, tid)
            raise ApiError(404, "not_found", "no such token route")
        raise ApiError(404, "not_found", "no such route")

    # -------- auth endpoints
    def api_setup(self, ip):
        global auth
        body = self._read_body()
        pw = body.get("password")
        if not isinstance(pw, str) or len(pw) < 8:
            raise ApiError(400, "weak_password", "password must be at least 8 characters")
        with _state_lock:
            if auth is not None:
                raise ApiError(409, "already_initialized", "admin already set up, please log in")
            stored = hash_password(pw)
            auth = {"username": "admin", "password": stored, "created_at": int(time.time())}
            atomic_write_json(AUTH_FILE, auth, 0o600)
        audit("human", "admin", ip, "setup", "ok")
        self._ok({"initialized": True})

    def api_login(self, ip):
        wait = rate_check(ip)
        if wait:
            audit("human", "unknown", ip, "login", "429_locked", "retry_after=%ds" % wait)
            raise ApiError(429, "rate_limited", "too many failures, try later", {"retry_after_sec": wait})
        body = self._read_body()
        pw = body.get("password")
        if auth is None:
            raise ApiError(409, "not_initialized", "admin password not set yet")
        if not isinstance(pw, str) or not verify_password(pw, auth["password"]):
            rate_fail(ip)
            audit("human", "unknown", ip, "login", "401_bad_credentials")
            raise ApiError(401, "bad_credentials", "wrong password")
        rate_reset(ip)
        val = secrets.token_urlsafe(32)
        with _state_lock:
            sessions[sha256_hex(val)] = {"expires": time.time() + SESSION_TTL, "created": int(time.time())}
            save_sessions()
        cookie = "%s=%s; HttpOnly; SameSite=Lax; Path=/" % (COOKIE_NAME, val)
        audit("human", "admin", ip, "login", "ok")
        self._ok({"username": "admin"}, headers={"Set-Cookie": cookie})

    def api_logout(self, ip):
        val, _ = self.has_valid_session()
        if val:
            with _state_lock:
                sessions.pop(sha256_hex(val), None)
                save_sessions()
            audit("human", "admin", ip, "logout", "ok")
        cookie = "%s=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0" % COOKIE_NAME
        self._ok({"logged_out": True}, headers={"Set-Cookie": cookie})

    def api_recover(self, ip):
        global auth
        wait = rate_check(ip)
        if wait:
            raise ApiError(429, "rate_limited", "too many failures, try later", {"retry_after_sec": wait})
        body = self._read_body()
        code = body.get("code")
        new_pw = body.get("new_password")
        if not isinstance(new_pw, str) or len(new_pw) < 8:
            raise ApiError(400, "weak_password", "new_password must be at least 8 characters")
        if auth is None:
            raise ApiError(409, "not_initialized", "admin password not set yet")
        with _state_lock:
            ok = False
            if code and not recovery["used"] and time.monotonic() < recovery["expires_mono"] and recovery["hash"]:
                ok = hmac.compare_digest(hash_recovery(str(code)), recovery["hash"])
            if not ok:
                rate_fail(ip)
                audit("recovery", "-", ip, "recover", "401_bad_or_expired_code")
                raise ApiError(401, "bad_recovery_code", "recovery code invalid, used, or expired")
            recovery["used"] = True
            recovery["hash"] = None
            auth["password"] = hash_password(new_pw)
            atomic_write_json(AUTH_FILE, auth, 0o600)
            sessions.clear()
            save_sessions()
        rate_reset(ip)
        audit("recovery", "recovery", ip, "recover", "ok", "admin password reset")
        self._ok({"recovered": True})

    def api_change_password(self, ip):
        actor = self.require_auth(need_manage=False)
        body = self._read_body()
        old = body.get("old_password")
        new = body.get("new_password")
        if not isinstance(new, str) or len(new) < 8:
            raise ApiError(400, "weak_password", "new_password must be at least 8 characters")
        if not isinstance(old, str) or not verify_password(old, auth["password"]):
            audit(actor[0], actor[1], ip, "password_change", "401_bad_old_password")
            raise ApiError(401, "bad_credentials", "old password wrong")
        val, _ = self.has_valid_session()
        cur_hash = sha256_hex(val) if val else None
        with _state_lock:
            auth["password"] = hash_password(new)
            atomic_write_json(AUTH_FILE, auth, 0o600)
            for k in list(sessions.keys()):
                if k != cur_hash:
                    sessions.pop(k, None)
            save_sessions()
        audit(actor[0], actor[1], ip, "password_change", "ok")
        self._ok({"changed": True})

    # -------- settings / status
    def api_put_settings(self, ip, actor):
        body = self._read_body()
        cand = body.get("settings", body)
        norm, err = apply_settings(cand)
        if err:
            audit(actor[0], actor[1], ip, "settings_update", "400_" + err[0], err[1])
            raise ApiError(400, err[0], err[1])
        audit(actor[0], actor[1], ip, "settings_update", "ok", "rev=%d" % settings_rev)
        self._ok({"settings": settings, "rev": settings_rev})

    def api_status(self, ip):
        cache_files, cache_bytes = cache_usage()
        nginx_running = nginx_proc is not None and nginx_proc.poll() is None
        self._ok({
            "build": read_build_info(),
            "uptime_sec": int(time.time() - START_TIME),
            "nginx": {"running": nginx_running, "pid": nginx_proc.pid if nginx_running else None},
            "cache": {
                "path": CACHE_DIR,
                "files": cache_files,
                "used_bytes": cache_bytes,
                "max_size_mb": settings["cache"]["max_size_mb"],
                "channels": sum(1 for c in settings.get("channels", []) if c.get("enabled")),
            },
            "settings_rev": settings_rev,
            "auth_initialized": auth is not None,
            "caller_ip": ip,
        })

    def api_audit(self):
        limit = 50
        try:
            q = urlparse(self.path).query
            m = re.search(r"(?:^|&)limit=(\d+)", q or "")
            if m:
                limit = max(1, min(500, int(m.group(1))))
        except Exception:
            pass
        lines = []
        try:
            with open(AUDIT_FILE, "r", encoding="utf-8") as f:
                lines = f.read().splitlines()[-limit:]
        except FileNotFoundError:
            lines = []
        recs = []
        for ln in lines:
            try:
                recs.append(json.loads(ln))
            except Exception:
                pass
        self._ok({"records": recs})

    def api_purge(self, ip, actor):
        # drain + remove cached objects; nginx treats vanished files as misses
        body = self._read_body()
        cid = body.get("channel")
        removed = 0
        freed = 0
        with _state_lock:
            if cid:
                if not any(c["id"] == cid for c in settings.get("channels", [])):
                    raise ApiError(404, "channel_not_found", "no such channel")
                targets = [_ch_dir(cid)]
            else:
                try:
                    targets = [os.path.join(CACHE_DIR, n) for n in os.listdir(CACHE_DIR) if n.startswith("ch_")]
                except OSError:
                    targets = []
            for base in targets:
                if not os.path.isdir(base):
                    continue
                for root, dirs, files in os.walk(base):
                    for fn in files:
                        p = os.path.join(root, fn)
                        try:
                            freed += os.path.getsize(p)
                            os.unlink(p)
                            removed += 1
                        except OSError:
                            pass
                for root, dirs, files in os.walk(base, topdown=False):
                    for d in dirs:
                        try:
                            os.rmdir(os.path.join(root, d))
                        except OSError:
                            pass
        audit(actor[0], actor[1], ip, "cache_purge", "ok",
              "channel=%s files=%d freed=%d" % (cid or "*", removed, freed))
        self._ok({"removed_files": removed, "freed_bytes": freed, "channel": cid})

    # -------- tokens
    def api_token_list(self):
        out = []
        now = time.time()
        for t in tokens:
            out.append({
                "id": t["id"],
                "name": t["name"],
                "scopes": t["scopes"],
                "prefix": t["prefix"],
                "created_at": t["created_at"],
                "expires_at": t["expires"],
                "expires_max_at": t["expires_max"],
                "revoked_at": t.get("revoked_at"),
                "last_used": t.get("last_used"),
                "status": token_status(t, now),
                "expires_in_days": max(0, int((t["expires"] - now) // 86400)) if token_status(t, now) == "active" else 0,
            })
        out.sort(key=lambda x: x["created_at"], reverse=True)
        self._ok({"tokens": out})

    def api_token_create(self, ip, actor):
        body = self._read_body()
        name = body.get("name", "")
        scopes = body.get("scopes", ["read"])
        ttl_days = body.get("ttl_days", 90)
        if not isinstance(name, str) or not (1 <= len(name) <= 64):
            raise ApiError(400, "bad_name", "name must be 1..64 chars")
        if not isinstance(scopes, list) or not scopes or not all(isinstance(s, str) and s in SAFE_SCOPES for s in scopes):
            raise ApiError(400, "bad_scopes", "scopes must be a non-empty subset of read/manage")
        scopes = sorted(set(scopes) | {"read"})
        if ttl_days not in KEY_TTL_CHOICES:
            raise ApiError(400, "bad_ttl", "ttl_days must be one of 30/90/180")
        now = int(time.time())
        secret = TOKEN_PREFIX + secrets.token_urlsafe(32)
        t = {
            "id": "k_" + secrets.token_hex(4),
            "name": name,
            "scopes": scopes,
            "prefix": secret[:8],
            "hash": sha256_hex(secret),
            "created_at": now,
            "expires": now + ttl_days * 86400,
            "expires_max": now + KEY_MAX_LIFETIME,
            "revoked_at": None,
            "last_used": None,
        }
        with _state_lock:
            tokens.append(t)
            save_tokens()
        audit(actor[0], actor[1], ip, "token_create", "ok", "id=%s name=%s scopes=%s" % (t["id"], name, ",".join(scopes)))
        self._ok({"token": secret, "id": t["id"], "name": name, "scopes": scopes,
                  "expires_at": t["expires"], "note": "token is shown only once"})

    def _find_token(self, tid):
        for t in tokens:
            if t["id"] == tid:
                return t
        raise ApiError(404, "token_not_found", "no such token")

    def api_token_revoke(self, ip, actor, tid):
        t = self._find_token(tid)
        with _state_lock:
            if not t.get("revoked_at"):
                t["revoked_at"] = int(time.time())
                save_tokens()
        audit(actor[0], actor[1], ip, "token_revoke", "ok", "id=%s" % tid)
        self._ok({"id": tid, "status": token_status(t)})

    def api_token_extend(self, ip, actor, tid):
        t = self._find_token(tid)
        body = self._read_body()
        days = body.get("days", 90)
        if days not in KEY_TTL_CHOICES:
            raise ApiError(400, "bad_days", "days must be one of 30/90/180")
        if t.get("revoked_at"):
            raise ApiError(409, "token_revoked", "revoked token cannot be extended")
        now = int(time.time())
        new_exp = min(now + days * 86400, t["expires_max"])
        if new_exp <= now:
            raise ApiError(409, "max_lifetime_reached", "token reached its maximum lifetime, issue a new one")
        with _state_lock:
            t["expires"] = new_exp
            save_tokens()
        audit(actor[0], actor[1], ip, "token_extend", "ok", "id=%s expires=%d" % (tid, new_exp))
        self._ok({"id": tid, "expires_at": new_exp, "expires_max_at": t["expires_max"]})

    def api_token_delete(self, ip, actor, tid):
        t = self._find_token(tid)
        if not t.get("revoked_at"):
            raise ApiError(409, "token_not_revoked", "revoke the token before deleting it")
        with _state_lock:
            tokens.remove(t)
            save_tokens()
        audit(actor[0], actor[1], ip, "token_delete", "ok", "id=%s" % tid)
        self._ok({"id": tid, "deleted": True})

    # -------- pages (tiny embedded UI)
    def _page_root(self):
        if auth is None:
            self._send(200, PAGE_SETUP, "text/html; charset=utf-8")
        else:
            self._send(200, PAGE_APP, "text/html; charset=utf-8")

    def _page_recover(self):
        # the code itself never leaves stdout; the page only shows the time window
        now_m = time.monotonic()
        now_w = time.time()
        if auth is None:
            status = ('<div class="alert warn">尚未初始化管理员密码，请先返回 <a href="./">首页</a> 设置。</div>')
        elif recovery["used"]:
            status = ('<div class="alert warn">本次启动的恢复码已被使用（已作废）。'
                      '如需再次重置，请重启容器获取新码，旧码永不恢复。</div>')
        elif now_m >= recovery["expires_mono"]:
            ex = time.strftime("%H:%M:%S", time.localtime(recovery["expires_wall"]))
            status = ('<div class="alert warn">本次启动的恢复码已于 ' + ex + ' 过期（现在 ' +
                      time.strftime("%H:%M:%S", time.localtime(now_w)) + '）。重启容器会生成新码，旧码永不恢复。</div>')
        else:
            left = int(recovery["expires_mono"] - now_m)
            ex = time.strftime("%H:%M:%S", time.localtime(recovery["expires_wall"]))
            status = ('<div class="alert ok">本次启动的恢复码有效至 ' + ex + '（还剩 ' +
                      '%d 分 %02d 秒），仅能使用一次。重启容器后此码作废。</div>' % (left // 60, left % 60))
        self._send(200, build_recover_page(status), "text/html; charset=utf-8")


# ---------------------------------------------------------------- health / status helpers


def _dir_usage(path):
    files = 0
    size = 0
    if os.path.isdir(path):
        for root, _dirs, fns in os.walk(path):
            for fn in fns:
                files += 1
                try:
                    size += os.path.getsize(os.path.join(root, fn))
                except OSError:
                    pass
    return files, size


def ensure_cache_dirs():
    """Create + chown cache dirs for configured channels (called after settings changes)."""
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
    except OSError:
        pass
    for ch in settings.get("channels", []):
        d = _ch_dir(ch["id"])
        try:
            os.makedirs(d, exist_ok=True)
            chown_nginx(d)
        except OSError:
            pass


def cache_usage(channel_id=None):
    if channel_id is not None:
        return _dir_usage(_ch_dir(channel_id))
    files = 0
    size = 0
    try:
        names = os.listdir(CACHE_DIR)
    except OSError:
        names = []
    for n in names:
        if n.startswith("ch_"):
            f, s = _dir_usage(os.path.join(CACHE_DIR, n))
            files += f
            size += s
    return files, size


# ---------------------------------------------------------------- traffic stats
# fed by nginx rc_stats access log (JSON lines), scanned incrementally by a tailer thread

_stats_lock = threading.Lock()
_stats = {}


def _totals_default():
    return {"req": 0, "hit": 0, "miss": 0, "local": 0, "err": 0,
            "bytes_hit": 0, "bytes_miss": 0, "bytes_local": 0}


def _chan_stats_default():
    return {"req": 0, "hit": 0, "miss": 0, "err": 0, "bytes_hit": 0, "bytes_miss": 0, "objects": {}}


def _stats_default():
    return {
        "v": 2,
        "offset": 0,
        "totals": _totals_default(),
        "hours": {},       # "YYYY-MM-DDTHH" -> {"hit":n,"miss":n,"local":n}
        "channels": {},    # channel id -> _chan_stats_default (with objects: uri -> {h,b,f,l,k})
        "since": int(time.time()),
    }


def load_stats():
    global _stats
    raw = load_json(STATS_FILE, None)
    base = _stats_default()
    if isinstance(raw, dict) and raw.get("v") == 2:
        for k in ("offset", "totals", "hours", "channels", "since"):
            if k in raw and isinstance(raw[k], type(base[k])):
                base[k] = raw[k]
        for k, v in _totals_default().items():
            base["totals"].setdefault(k, v)
    _stats = base


def save_stats():
    with _stats_lock:
        snap = json.loads(json.dumps(_stats))
    try:
        atomic_write_json(STATS_FILE, snap, 0o644)
    except OSError as e:
        log("stats save failed: %s" % e)


def _chan_for_uri(uri):
    best = None
    for ch in settings.get("channels", []):
        p = ch["prefix"]
        if uri.startswith(p) and (best is None or len(p) > len(best["prefix"])):
            best = ch
    return best["id"] if best else None


def _scan_stats_log():
    try:
        size = os.path.getsize(STATS_LOG)
    except OSError:
        return
    with _stats_lock:
        off = _stats["offset"]
        if size < off:      # rotated / truncated
            off = 0
        if size == off:
            return
        try:
            with open(STATS_LOG, "r", encoding="utf-8", errors="replace") as f:
                f.seek(off)
                chunk = f.read()
                new_off = f.tell()
        except OSError:
            return
        t = _stats["totals"]
        hours = _stats["hours"]
        chmap = _stats["channels"]
        now = int(time.time())
        for line in chunk.split("\n"):
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            ts = str(r.get("t", ""))
            hour = ts[:13] if len(ts) >= 13 else ""
            uri = str(r.get("u", ""))
            try:
                status = int(r.get("s", 0))
                b = int(r.get("b", 0) or 0)
            except Exception:
                status, b = 0, 0
            c = str(r.get("c", "") or "")
            t["req"] += 1
            hb = hours.setdefault(hour, {"hit": 0, "miss": 0, "local": 0})
            if c == "":
                continue
            ch_id = _chan_for_uri(uri)
            if ch_id is None:
                continue
            cs = chmap.get(ch_id)
            if cs is None:
                cs = _chan_stats_default()
                chmap[ch_id] = cs
            cs["req"] += 1
            if c in ("HIT", "STALE", "UPDATING", "REVALIDATED"):
                t["hit"] += 1
                t["bytes_hit"] += b
                hb["hit"] += 1
                cs["hit"] += 1
                cs["bytes_hit"] += b
                is_hit = True
            else:  # MISS / EXPIRED / BYPASS
                t["miss"] += 1
                t["bytes_miss"] += b
                hb["miss"] += 1
                cs["miss"] += 1
                cs["bytes_miss"] += b
                is_hit = False
            if status >= 500:
                t["err"] += 1
                cs["err"] += 1
            if status == 200:
                objs = cs["objects"]
                p = objs.get(uri)
                if p is None:
                    if len(objs) >= 8000:
                        continue
                    p = {"h": 0, "b": b, "f": now, "l": now, "k": 1}
                    objs[uri] = p
                if is_hit:
                    p["h"] += 1
                p["b"] = max(p.get("b", 0), b)
                p["l"] = now
                p["k"] = 1
        _stats["offset"] = new_off
        if len(hours) > 72:
            for k in sorted(hours.keys())[:-72]:
                hours.pop(k, None)


def stats_tracker():
    last_save = time.time()
    while not IS_SHUTTING_DOWN:
        time.sleep(1)
        try:
            _scan_stats_log()
        except Exception as e:
            log("stats scan error: %r" % e)
        if time.time() - last_save >= 15 and not IS_SHUTTING_DOWN:
            save_stats()
            last_save = time.time()


def build_stats_payload():
    with _stats_lock:
        t = dict(_stats["totals"])
        hours = json.loads(json.dumps(_stats["hours"]))
        chdata = json.loads(json.dumps(_stats["channels"]))
        since = _stats["since"]
    cfg_chs = settings.get("channels", [])
    by_id = {ch["id"]: ch for ch in cfg_chs}
    max_total_mb = 0
    channels_out = []
    global_objs = []
    total_objects = 0
    for ch in cfg_chs:
        cid = ch["id"]
        cs = chdata.get(cid) or _chan_stats_default()
        objs = cs.get("objects") or {}
        files, used = cache_usage(cid)
        lookups = cs.get("hit", 0) + cs.get("miss", 0)
        tops = []
        for uri, p in objs.items():
            if not p.get("k"):
                continue
            size = p.get("b", 0)
            item = {"uri": uri, "name": uri.rsplit("/", 1)[-1], "hits": p.get("h", 0),
                    "size": size, "cached": True, "channel": cid}
            global_objs.append(item)
            tops.append(item)
        tops.sort(key=lambda x: (-x["hits"], -x["size"]))
        obj_count = sum(1 for p in objs.values() if p.get("k"))
        total_objects += obj_count
        quota = ch["quota_mb"] or settings["cache"]["max_size_mb"]
        if ch.get("enabled"):
            max_total_mb += quota
        channels_out.append({
            "id": cid, "label": ch["label"], "enabled": ch["enabled"], "prefix": ch["prefix"],
            "rewrite": ch["rewrite"], "meta_ttl_minutes": ch["meta_ttl_minutes"],
            "artifact_ttl_minutes": ch["artifact_ttl_minutes"], "quota_mb": quota,
            "objects": obj_count, "files": files, "used_bytes": used,
            "hit_rate": round(100.0 * cs.get("hit", 0) / lookups, 1) if lookups else 0.0,
            "req": cs.get("req", 0), "hit": cs.get("hit", 0), "miss": cs.get("miss", 0),
            "bytes_hit": cs.get("bytes_hit", 0), "bytes_miss": cs.get("bytes_miss", 0),
            "top": tops[:6],
        })
    global_objs.sort(key=lambda x: (-x["hits"], -x["size"]))
    now_h = time.localtime()
    series = []
    for i in range(23, -1, -1):
        lt = time.localtime(time.time() - i * 3600)
        key = time.strftime("%Y-%m-%dT%H", lt)
        hb = hours.get(key, {})
        series.append({"h": time.strftime("%H", lt), "hit": hb.get("hit", 0),
                       "miss": hb.get("miss", 0)})
    lookups = t["hit"] + t["miss"]
    files, used = cache_usage()
    max_bytes = max_total_mb * 1048576
    return {
        "since": since,
        "totals": t,
        "hit_rate": round(100.0 * t["hit"] / lookups, 1) if lookups else 0.0,
        "saved_bytes": t["bytes_hit"],
        "cached": {"objects": total_objects, "files": files, "used_bytes": used,
                   "max_size_mb": max_total_mb,
                   "used_pct": round(100.0 * used / max_bytes, 2) if max_bytes else 0},
        "channels": channels_out,
        "top": global_objs[:12],
        "series": series,
    }


# ---------------------------------------------------------------- nginx supervisor


def chown_nginx(path):
    try:
        pw = pwd.getpwnam("nginx")
    except KeyError:
        return
    try:
        os.chown(path, pw.pw_uid, pw.pw_gid)
    except OSError:
        pass


def ensure_dirs():
    os.makedirs(CONFIG_DIR, exist_ok=True)
    os.makedirs(CACHE_DIR, exist_ok=True)
    os.makedirs("/run/nginx", exist_ok=True)
    os.makedirs(os.path.dirname(NGINX_CONF), exist_ok=True)
    os.makedirs(STATS_DIR, exist_ok=True)
    chown_nginx(STATS_DIR)
    try:
        for n in os.listdir(CACHE_DIR):
            if not n.startswith("ch_"):
                continue
            for root, dirs, files in os.walk(os.path.join(CACHE_DIR, n)):
                chown_nginx(root)
                for d in dirs:
                    chown_nginx(os.path.join(root, d))
                for f in files:
                    chown_nginx(os.path.join(root, f))
    except OSError:
        pass
    ensure_cache_dirs()


def nginx_watchdog():
    global nginx_proc
    while not IS_SHUTTING_DOWN:
        time.sleep(2)
        if IS_SHUTTING_DOWN:
            break
        if nginx_proc is not None and nginx_proc.poll() is not None:
            log("nginx exited with %s, restarting in 1s" % nginx_proc.returncode)
            time.sleep(1)
            if IS_SHUTTING_DOWN:
                break
            # a dead master can leave workers holding :8080; clear them first
            subprocess.run(["pkill", "-9", "nginx"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.5)
            nginx_proc = subprocess.Popen(["nginx", "-g", "daemon off;", "-c", NGINX_MAIN])
            log("nginx restarted pid=%d" % nginx_proc.pid)


def start_nginx():
    global nginx_proc
    ok, out = nginx_test()
    if not ok:
        log("nginx -t failed: %s" % out)
        return False
    nginx_proc = subprocess.Popen(["nginx", "-g", "daemon off;", "-c", NGINX_MAIN])
    log("nginx started pid=%d" % nginx_proc.pid)
    threading.Thread(target=nginx_watchdog, daemon=True).start()
    return True


def stop_nginx():
    global IS_SHUTTING_DOWN
    IS_SHUTTING_DOWN = True
    if nginx_proc is not None and nginx_proc.poll() is None:
        try:
            nginx_proc.terminate()
            nginx_proc.wait(timeout=8)
        except Exception:
            try:
                nginx_proc.kill()
            except Exception:
                pass
    log("nginx stopped")


# ---------------------------------------------------------------- main


def main():
    global settings, settings_rev, auth, sessions, tokens, recovery

    ensure_dirs()

    # settings
    raw = load_json(SETTINGS_FILE, None)
    if raw is None:
        norm, err = validate_settings(DEFAULT_SETTINGS)
        assert err is None
        atomic_write_json(SETTINGS_FILE, norm, 0o644)
    else:
        norm, err = validate_settings(raw)
        if err:
            log("stored settings invalid (%s), falling back to defaults" % err)
            norm, _ = validate_settings(DEFAULT_SETTINGS)
        else:
            norm, migrated = _migrate_v3_kwrt(raw, norm)
            if migrated:
                atomic_write_json(SETTINGS_FILE, norm, 0o644)
                log("settings migrated to schema 3: added built-in kwrt channel")
    settings = norm
    settings_rev = 1
    _write_index_page(settings)
    ensure_cache_dirs()
    with open(NGINX_CONF, "w", encoding="utf-8") as f:
        f.write(render_nginx_conf(settings))

    # auth state
    a = load_json(AUTH_FILE, None, mode="auth")
    auth = a if isinstance(a, dict) else None
    s = load_json(SESSIONS_FILE, {"sessions": {}})
    sessions = s.get("sessions", {}) if isinstance(s, dict) else {}
    tk = load_json(TOKENS_FILE, {"tokens": []})
    tokens = tk.get("tokens", []) if isinstance(tk, dict) else []

    # per-boot recovery code: only to stdout, memory only, short TTL, one-time
    code = new_recovery_code()
    recovery = {"hash": hash_recovery(code), "expires_mono": time.monotonic() + RECOVERY_TTL_SEC,
                "expires_wall": time.time() + RECOVERY_TTL_SEC, "used": False}

    info = read_build_info()
    log("repo-cache build=%s commit=%s" % (info.get("build_id"), info.get("commit")))
    log("auth_initialized=%s  cache_dir=%s  channels=%d (enabled=%d)" % (
        auth is not None, CACHE_DIR, len(settings["channels"]),
        sum(1 for c in settings["channels"] if c["enabled"])))
    log("RECOVERY CODE: %s   (valid %d min from now, one-time, only resets admin password)" % (code, RECOVERY_TTL_SEC // 60))
    log("recovery flow: open http://<host>%s/_admin/recover first, then restart the container and read the new code here" % ("" if PUBLIC_PORT == 80 else ":%d" % PUBLIC_PORT))

    load_stats()

    if not start_nginx():
        log("FATAL: nginx config test failed at boot")
        return 1
    threading.Thread(target=stats_tracker, daemon=True).start()
    threading.Thread(target=health_loop, daemon=True).start()

    srv = ThreadingHTTPServer(("127.0.0.1", ADMIN_PORT), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log("admin api listening on 127.0.0.1:%d (proxied at /_admin/)" % ADMIN_PORT)

    stop_evt = threading.Event()

    def _sig(signum, _frame):
        log("signal %d received, shutting down" % signum)
        stop_evt.set()

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)

    while not stop_evt.is_set():
        stop_evt.wait(1)

    stop_nginx()
    _scan_stats_log()
    save_stats()
    srv.shutdown()
    log("bye")
    return 0


# ---------------------------------------------------------------- embedded pages

STYLE = """
:root{--bg:#060a17;--bg2:#0a1124;--card:rgba(15,23,45,.72);--card2:rgba(22,31,58,.6);--ink:#e8eeff;--muted:#8ea0c9;--line:rgba(130,150,220,.16);--accent:#6366f1;--accent2:#8b5cf6;--cyan:#22d3ee;--ok:#34d399;--warn:#fbbf24;--err:#f87171;--r:16px}
*{box-sizing:border-box}
html,body{margin:0;padding:0}
body{font:14px/1.65 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;color:var(--ink);background:var(--bg);min-height:100vh;-webkit-font-smoothing:antialiased;position:relative;overflow-x:hidden}
body:before{content:"";position:fixed;inset:0;z-index:-2;background:
 radial-gradient(900px 480px at 12% -8%,rgba(99,102,241,.28),transparent 65%),
 radial-gradient(760px 420px at 92% 0,rgba(34,211,238,.16),transparent 60%),
 radial-gradient(900px 600px at 50% 110%,rgba(139,92,246,.14),transparent 65%),
 linear-gradient(180deg,#070c1c 0,#060a17 100%)}
body:after{content:"";position:fixed;inset:0;z-index:-1;pointer-events:none;opacity:.55;background-image:linear-gradient(rgba(120,140,230,.07) 1px,transparent 1px),linear-gradient(90deg,rgba(120,140,230,.07) 1px,transparent 1px);background-size:44px 44px;-webkit-mask-image:radial-gradient(1000px 600px at 50% 0,#000 0,transparent 78%);mask-image:radial-gradient(1000px 600px at 50% 0,#000 0,transparent 78%)}
a{color:#8fb4ff;text-decoration:none}
a:hover{text-decoration:underline}
input,textarea,select,button{font:inherit;color:inherit}
input,textarea,select{width:100%;padding:9px 12px;border:1px solid var(--line);border-radius:10px;background:rgba(8,13,30,.72);outline:none;transition:border-color .15s,box-shadow .15s}
input::placeholder,textarea::placeholder{color:#5c6d94}
input:focus,textarea:focus,select:focus{border-color:var(--accent);box-shadow:0 0 0 3px rgba(99,102,241,.22)}
select option{background:#0d1530}
textarea{resize:vertical;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px;line-height:1.55}
button{cursor:pointer;border:0;border-radius:10px;padding:9px 16px;background:linear-gradient(135deg,#6366f1,#8b5cf6);color:#fff;font-weight:600;box-shadow:0 0 0 1px rgba(139,130,255,.35),0 10px 24px -10px rgba(99,102,241,.7);transition:transform .05s,filter .15s}
button:hover{filter:brightness(1.1)}
button:active{transform:translateY(1px)}
button.ghost{background:rgba(255,255,255,.04);color:var(--ink);border:1px solid var(--line);box-shadow:none;font-weight:500;padding:7px 12px}
button.ghost:hover{background:rgba(255,255,255,.08);border-color:rgba(150,170,240,.35)}
button.ghost.danger{color:#fca5a5}
button.sm{padding:5px 10px;font-size:12.5px;border-radius:8px}
label{display:block;font-size:12px;color:var(--muted);margin:0 0 5px;font-weight:500;letter-spacing:.02em}
.field{margin-bottom:14px}
.row{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.grid2{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px}
.grid4{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px}
@media(max-width:860px){.grid2,.grid4{grid-template-columns:1fr}}
.topbar{position:sticky;top:0;z-index:20;background:rgba(8,13,30,.72);backdrop-filter:saturate(1.4) blur(14px);border-bottom:1px solid var(--line)}
.wrap{max-width:1120px;margin:0 auto;padding:0 22px}
.bar{display:flex;align-items:center;gap:12px;height:62px}
.brand{display:flex;align-items:center;gap:11px;min-width:0}
.logo{width:34px;height:34px;border-radius:10px;display:grid;place-items:center;background:linear-gradient(135deg,#6366f1,#22d3ee);color:#fff;font-size:17px;box-shadow:0 0 22px rgba(99,102,241,.55)}
.brand b{display:block;font-size:15px;line-height:1.2;letter-spacing:.02em}
.brand small{display:block;font-size:11.5px;color:var(--muted);letter-spacing:.04em;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.spacer{flex:1}
.topbar a.pill,.topbar button{white-space:nowrap;flex-shrink:0}
@media(max-width:760px){.brand small{display:none}.wrap{padding:0 12px}.bar{gap:8px}}
main{max-width:1120px;margin:0 auto;padding:26px 22px 70px}
.hero-title{display:flex;align-items:baseline;gap:12px;margin:0 0 14px}
.hero-title h1{font-size:18px;margin:0;letter-spacing:.03em}
.hero-title span{color:var(--muted);font-size:12.5px}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--r);box-shadow:0 1px 0 rgba(255,255,255,.04) inset,0 24px 48px -30px rgba(0,0,0,.85);padding:20px 22px;margin-bottom:18px;backdrop-filter:blur(6px)}
.card h2{font-size:14px;margin:0 0 14px;display:flex;align-items:center;gap:8px;font-weight:700;letter-spacing:.03em}
.card h2 .hint{font-weight:400;color:var(--muted);font-size:12px;letter-spacing:0}
.card h2:before{content:"";width:3px;height:14px;border-radius:2px;background:linear-gradient(180deg,#22d3ee,#6366f1);box-shadow:0 0 10px rgba(34,211,238,.6)}
.stat{position:relative;background:linear-gradient(160deg,rgba(24,34,66,.85),rgba(12,19,40,.85));border:1px solid var(--line);border-radius:var(--r);padding:16px 18px;box-shadow:0 1px 0 rgba(255,255,255,.05) inset,0 18px 36px -26px rgba(0,0,0,.9);overflow:hidden}
.stat:before{content:"";position:absolute;left:0;top:0;right:0;height:1px;background:linear-gradient(90deg,transparent,rgba(120,160,255,.55),transparent)}
.stat .k{font-size:12px;color:var(--muted);letter-spacing:.05em;text-transform:uppercase}
.stat .v{font-size:24px;font-weight:700;margin-top:4px;letter-spacing:-.01em;font-variant-numeric:tabular-nums}
.stat .v .u{font-size:12px;color:var(--muted);font-weight:500;margin-left:4px;letter-spacing:.02em}
.stat .sub{font-size:12px;color:var(--muted);margin-top:4px}
.stat.cyan .v{color:#67e8f9;text-shadow:0 0 18px rgba(34,211,238,.35)}
.stat.violet .v{color:#c4b5fd;text-shadow:0 0 18px rgba(139,92,246,.35)}
.stat.green .v{color:#6ee7b7;text-shadow:0 0 18px rgba(52,211,153,.3)}
.stat.amber .v{color:#fcd34d;text-shadow:0 0 18px rgba(251,191,36,.28)}
.pill{display:inline-flex;align-items:center;gap:6px;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:600;background:rgba(99,102,241,.16);color:#a5b4fc;border:1px solid rgba(99,102,241,.28)}
.pill.ok{background:rgba(52,211,153,.12);color:#6ee7b7;border-color:rgba(52,211,153,.3)}
.pill.err{background:rgba(248,113,113,.12);color:#fca5a5;border-color:rgba(248,113,113,.3)}
.pill.warn{background:rgba(251,191,36,.12);color:#fcd34d;border-color:rgba(251,191,36,.3)}
.pill.gray{background:rgba(148,163,184,.1);color:var(--muted);border-color:rgba(148,163,184,.2)}
.pill.cyan{background:rgba(34,211,238,.12);color:#67e8f9;border-color:rgba(34,211,238,.3)}
.dot{width:7px;height:7px;border-radius:50%;background:currentColor;display:inline-block;box-shadow:0 0 8px currentColor}
.bar-bg{height:8px;background:rgba(255,255,255,.07);border-radius:999px;overflow:hidden;margin-top:10px}
.bar-fg{height:100%;background:linear-gradient(90deg,#22d3ee,#6366f1,#a855f7);border-radius:999px;transition:width .4s;box-shadow:0 0 12px rgba(99,102,241,.6)}
table{border-collapse:separate;border-spacing:0;width:100%;font-size:13px}
th{font-size:11.5px;color:var(--muted);font-weight:600;text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);letter-spacing:.05em;text-transform:uppercase}
td{padding:9px 10px;border-bottom:1px solid rgba(130,150,220,.09);vertical-align:middle}
tr:last-child td{border-bottom:0}
code,.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px}
.msg{font-size:12.5px}
.msg.ok{color:#6ee7b7}.msg.err{color:#fca5a5}
.alert{display:flex;gap:10px;align-items:flex-start;padding:11px 14px;border-radius:11px;font-size:13px;margin-bottom:14px;border:1px solid}
.alert.warn{background:rgba(251,191,36,.08);border-color:rgba(251,191,36,.3);color:#fde68a}
.alert.ok{background:rgba(52,211,153,.08);border-color:rgba(52,211,153,.3);color:#a7f3d0}
.alert.err{background:rgba(248,113,113,.08);border-color:rgba(248,113,113,.3);color:#fecaca}
.alert.info{background:rgba(99,102,241,.1);border-color:rgba(99,102,241,.3);color:#c7d2fe}
.auth{min-height:100vh;display:grid;place-items:center;padding:24px}
.auth-card{width:100%;max-width:400px;background:linear-gradient(170deg,rgba(22,31,60,.9),rgba(10,16,36,.92));border-radius:20px;padding:34px 32px 28px;border:1px solid rgba(120,140,230,.22);box-shadow:0 0 0 1px rgba(255,255,255,.03) inset,0 30px 70px -30px rgba(0,0,0,.9),0 0 60px -30px rgba(99,102,241,.5);backdrop-filter:blur(8px)}
.auth-head{text-align:center;margin-bottom:24px}
.auth-head .logo{width:48px;height:48px;border-radius:14px;margin:0 auto 14px;font-size:23px}
.auth-head h1{font-size:19px;margin:0 0 4px;letter-spacing:.03em}
.auth-head p{color:var(--muted);font-size:13px;margin:0}
.auth-card button{width:100%;padding:11px}
.linkline{text-align:center;margin-top:16px;font-size:13px;color:var(--muted)}
.steps{counter-reset:s;margin:0 0 16px;padding:0;list-style:none}
.steps li{position:relative;padding-left:30px;margin-bottom:8px;color:#cbd5e1;font-size:13px}
.steps li:before{counter-increment:s;content:counter(s);position:absolute;left:0;top:1px;width:20px;height:20px;border-radius:50%;background:rgba(99,102,241,.2);color:#a5b4fc;font-size:12px;font-weight:700;display:grid;place-items:center;border:1px solid rgba(99,102,241,.35)}
.steps code{background:rgba(255,255,255,.06);padding:1px 6px;border-radius:6px;color:#a5f3fc}
.tokenbox{margin-top:12px;padding:12px 14px;background:#050914;color:#a5f3fc;border:1px solid rgba(34,211,238,.3);border-radius:11px;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12.5px;word-break:break-all;display:flex;gap:10px;align-items:center}
.tokenbox span{flex:1}
details{margin-top:12px}
summary{cursor:pointer;color:var(--muted);font-size:12.5px;user-select:none}
pre.json{background:rgba(5,9,20,.8);border:1px solid var(--line);border-radius:11px;padding:12px;font-size:12px;overflow:auto;margin:10px 0 0;max-height:260px;color:#c7d2fe}
.log{font-size:12.5px}
.log .r{display:grid;grid-template-columns:150px 96px 1fr 130px;gap:8px;padding:7px 4px;border-bottom:1px solid rgba(130,150,220,.09)}
.log .r:last-child{border-bottom:0}
.log .t{color:var(--muted);font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px}
.log .a{color:var(--muted);text-align:right;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px}
@media(max-width:760px){.log .r{grid-template-columns:1fr 1fr}}
.donut{display:flex;align-items:center;gap:14px}
.donut svg{flex:none}
.donut .num{font-size:26px;font-weight:700;color:#c4b5fd;font-variant-numeric:tabular-nums;line-height:1.1;text-shadow:0 0 18px rgba(139,92,246,.4)}
.donut .cap{font-size:12px;color:var(--muted);margin-top:2px}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px}
.chart{width:100%;height:auto;display:block}
.legend{display:flex;gap:16px;font-size:12px;color:var(--muted);margin-top:6px}
.legend i{display:inline-block;width:9px;height:9px;border-radius:3px;margin-right:5px;vertical-align:-1px}
.hbar{display:grid;grid-template-columns:110px 1fr 70px;gap:10px;align-items:center;margin-bottom:9px;font-size:12.5px}
.hbar .lbl{color:#cbd5e1;font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.hbar .trk{height:9px;background:rgba(255,255,255,.06);border-radius:999px;overflow:hidden}
.hbar .fil{height:100%;border-radius:999px;background:linear-gradient(90deg,#22d3ee,#6366f1);box-shadow:0 0 10px rgba(99,102,241,.5)}
.hbar .val{text-align:right;color:var(--muted);font-variant-numeric:tabular-nums}
.rank{display:inline-grid;place-items:center;width:20px;height:20px;border-radius:6px;background:rgba(99,102,241,.18);color:#a5b4fc;font-size:11px;font-weight:700;margin-right:8px}
.empty{color:var(--muted);text-align:center;padding:26px 0;font-size:13px}
"""


def _shell(title, body, cls=""):
    return ("<!doctype html><html lang=\"zh\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>%s</title><style>%s</style></head><body%s>%s</body></html>"
            % (title, STYLE, (' class="%s"' % cls) if cls else "", body))


_LOGO = '<span class="logo">▣</span>'

PAGE_SETUP = _shell("初始化 · 仓库缓存站", """
<div class="auth"><div class="auth-card">
  <div class="auth-head">%%LOGO%%<h1>欢迎使用仓库缓存站</h1><p>首次启动，请设置管理员密码</p></div>
  <div class="alert info">管理员账号固定为 <b>admin</b>，不可修改。密码至少 8 位，不设默认密码。</div>
  <div class="field"><label>新密码</label><input id="p1" type="password" placeholder="至少 8 位" autocomplete="new-password"></div>
  <div class="field"><label>确认密码</label><input id="p2" type="password" placeholder="再输入一次" autocomplete="new-password"></div>
  <button onclick="go()">设置密码并进入</button>
  <div id="m" class="msg err" style="text-align:center;margin-top:12px"></div>
</div></div>
<script>
async function go(){
  const a=document.getElementById('p1').value,b=document.getElementById('p2').value,m=document.getElementById('m');
  m.textContent='';
  if(a.length<8){m.textContent='密码至少 8 位';return}
  if(a!==b){m.textContent='两次输入不一致';return}
  const r=await fetch('api/v1/setup',{method:'POST',headers:{'Content-Type':'application/json','X-Requested-With':'repo-cache-admin'},body:JSON.stringify({password:a})});
  const j=await r.json();
  if(j.ok){location.reload()}else{m.textContent=(j.error&&j.error.message)||'设置失败'}
}
document.getElementById('p2').addEventListener('keydown',e=>{if(e.key==='Enter')go()});
</script>""".replace("%%LOGO%%", _LOGO), "authpage")


def build_recover_page(status_html):
    return _shell("恢复密码 · 仓库缓存站", """
<div class="auth"><div class="auth-card">
  <div class="auth-head">%%LOGO%%<h1>用恢复码重置密码</h1><p>忘记管理员密码时的唯一通道</p></div>
  %%STATUS%%
  <ol class="steps">
    <li><b>先保持本页打开</b></li>
    <li>重启容器：<code>docker restart alpine-repo-cache</code></li>
    <li>看日志取新码：<code>docker logs alpine-repo-cache | grep "RECOVERY CODE"</code></li>
    <li>5 分钟内粘贴到下面并设置新密码</li>
  </ol>
  <div class="field"><label>恢复码（形如 XXXX-XXXX-XXXX-XXXX）</label><input id="c" placeholder="XXXX-XXXX-XXXX-XXXX" autocomplete="off" style="letter-spacing:.08em;text-transform:uppercase"></div>
  <div class="field"><label>新密码（至少 8 位）</label><input id="p" type="password" autocomplete="new-password"></div>
  <button onclick="go()">重置密码</button>
  <div id="m" class="msg err" style="text-align:center;margin-top:12px"></div>
  <div class="linkline"><a href="./">返回登录</a></div>
</div></div>
<script>
async function go(){
  const m=document.getElementById('m');m.textContent='';
  const r=await fetch('api/v1/recover',{method:'POST',headers:{'Content-Type':'application/json','X-Requested-With':'repo-cache-admin'},body:JSON.stringify({code:document.getElementById('c').value,new_password:document.getElementById('p').value})});
  const j=await r.json();
  if(j.ok){m.className='msg ok';m.textContent='已重置，2 秒后返回登录页';setTimeout(()=>location.href='./',1600)}
  else{m.className='msg err';m.textContent=(j.error&&j.error.message)||'重置失败'}
}
</script>""".replace("%%LOGO%%", _LOGO).replace("%%STATUS%%", status_html), "authpage")


PAGE_APP = _shell("管理 · 仓库缓存站", """
<header class="topbar"><div class="wrap bar">
  <div class="brand">%%LOGO%%<div><b>仓库缓存站</b><small>REPO-CACHE · UNIVERSAL PACKAGE MIRROR &amp; EDGE CACHE</small></div></div>
  <div class="spacer"></div>
  <span id="who" class="pill gray" style="display:none"><span class="dot"></span>admin</span>
  <a id="rec" class="pill gray" href="recover" style="display:none">恢复码</a>
  <button id="chbtn" class="ghost sm" onclick="chpw()" style="display:none">修改密码</button>
  <button id="lgbtn" class="ghost sm danger" onclick="logout()" style="display:none">退出</button>
</div></header>

<div id="loginview" class="auth" style="min-height:calc(100vh - 62px)">
  <div class="auth-card">
    <div class="auth-head">%%LOGO%%<h1>登录管理后台</h1><p>通用仓库缓存站 · repo-cache</p></div>
    <div class="field"><label>管理员密码</label><input id="pw" type="password" placeholder="输入密码" autocomplete="current-password"></div>
    <button onclick="login()">登 录</button>
    <div id="lm" class="msg err" style="display:block;text-align:center;margin-top:10px;min-height:18px"></div>
    <div class="linkline">忘记密码？<a href="recover">用恢复码重置</a></div>
  </div>
</div>

<main id="app" style="display:none">
  <div class="hero-title"><h1>运行总览</h1><span id="updated">—</span></div>
  <div class="grid4" style="margin-bottom:16px">
    <div class="stat violet">
      <div class="k">缓存命中率</div>
      <div class="donut" style="margin-top:8px">
        <svg width="78" height="78" viewBox="0 0 100 100">
          <circle cx="50" cy="50" r="40" fill="none" stroke="rgba(255,255,255,.08)" stroke-width="9"></circle>
          <circle id="ring" cx="50" cy="50" r="40" fill="none" stroke="url(#rg)" stroke-width="9" stroke-linecap="round" stroke-dasharray="251.3" stroke-dashoffset="251.3" transform="rotate(-90 50 50)" style="transition:stroke-dashoffset .6s"></circle>
          <defs><linearGradient id="rg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#22d3ee"/><stop offset="1" stop-color="#a855f7"/></linearGradient></defs>
        </svg>
        <div><div class="num" id="h-rate">0%</div><div class="cap" id="h-rate-sub">—</div></div>
      </div>
    </div>
    <div class="stat cyan">
      <div class="k">已缓存对象</div>
      <div class="v"><span id="h-obj">0</span><span class="u">个文件对象</span></div>
      <div class="sub" id="h-idx">—</div>
      <div class="chips" id="h-chan"></div>
    </div>
    <div class="stat green">
      <div class="k">缓存占用</div>
      <div class="v"><span id="h-used">0 B</span></div>
      <div class="bar-bg"><div class="bar-fg" id="h-bar" style="width:0"></div></div>
      <div class="sub" id="h-used-sub">上限 —</div>
    </div>
    <div class="stat amber">
      <div class="k">回源节省流量</div>
      <div class="v"><span id="h-saved">0 B</span></div>
      <div class="sub" id="h-saved-sub">—</div>
      <div class="sub" id="h-svc" style="margin-top:6px">—</div>
    </div>
  </div>

  <div class="grid2" style="margin-bottom:18px">
    <div class="card" style="margin-bottom:0">
      <h2>近 24 小时请求趋势 <span class="hint">按小时聚合</span></h2>
      <div id="chart-hours"></div>
      <div class="legend"><span><i style="background:#22d3ee"></i>缓存命中 HIT</span><span><i style="background:#f59e0b"></i>回源 MISS</span></div>
    </div>
    <div class="card" style="margin-bottom:0">
      <h2>各通道缓存分布 <span class="hint">按占用空间</span></h2>
      <div id="chart-chan"></div>
    </div>
  </div>

  <div class="card">
    <h2>热门缓存对象 TOP <span class="hint">跨通道按命中次数排序</span></h2>
    <div style="overflow:auto"><table id="top-table"><thead><tr><th>#</th><th>对象</th><th>通道</th><th>命中</th><th>大小</th></tr></thead><tbody></tbody></table></div>
  </div>

  <div class="card">
    <h2>仓库通道 <span class="hint">apk / apt / yum / pip / npm / maven / go / crates / conda / android 等</span></h2>
    <div class="row" style="margin-bottom:12px">
      <div style="flex:1;min-width:200px"><select id="tplsel"></select></div>
      <button onclick="addTpl()">添加通道</button>
      <button class="ghost" onclick="reloadCfg()">重新读取</button>
      <span id="chmsg" class="msg"></span>
    </div>
    <div id="chlist"><div class="empty">加载中…</div></div>
  </div>

  <div class="card">
    <h2>全局缓存设置 <span class="hint">保存即校验并热加载 nginx，失败自动回滚</span></h2>
    <div class="grid2">
      <div class="field"><label>默认缓存上限 max_size（MB，通道未单独设置配额时生效）</label><input id="c-max" type="number" min="100"></div>
      <div class="field"><label>闲置淘汰 inactive（天，填 0 表示永不因闲置淘汰）</label><input id="c-ina" type="number" min="0"></div>
    </div>
    <div class="row"><button onclick="saveGlobal()">保存全局设置</button><span id="cm2" class="msg"></span></div>
    <details><summary>查看当前 settings 原文 / 导出 / 导入</summary>
      <pre class="json" id="rawcfg"></pre>
      <div class="row" style="margin-top:8px"><button class="ghost sm" onclick="exportCfg()">下载 settings.json</button></div>
      <div class="field" style="margin-top:10px"><label>粘贴 settings JSON 后导入（会覆盖当前全部通道与全局设置）</label><textarea id="impcfg" rows="3" placeholder="{ ... }"></textarea></div>
      <div class="row"><button class="ghost sm" onclick="importCfg()">应用导入</button><span id="im" class="msg"></span></div>
    </details>
  </div>

  <div class="card">
    <h2>缓存控制 <span class="hint">已缓存内容随时可丢弃，后续请求自动回源</span></h2>
    <div class="row"><button class="ghost danger" onclick="purge()">清空全部缓存</button><span id="pm" class="msg"></span><span class="hint" style="color:var(--muted);font-size:12px">只清空缓存目录，不动配置；后续请求自动回源</span></div>
  </div>

  <div class="card">
    <h2>API 令牌 <span class="hint">机器凭据，只显示一次；脚本/面板用 Authorization: Bearer 调用</span></h2>
    <div class="row" style="margin-bottom:12px">
      <div style="flex:1;min-width:160px"><input id="tn" placeholder="名称，如 build-script"></div>
      <div style="width:140px"><select id="ts"><option value="read">只读 read</option><option value="manage">管理 manage</option></select></div>
      <div style="width:120px"><select id="tt"><option value="30">30 天</option><option value="90" selected>90 天</option><option value="180">180 天</option></select></div>
      <button onclick="newTok()">签发令牌</button>
    </div>
    <div id="tokbox" class="tokenbox" style="display:none"><span id="toktext"></span><button class="ghost sm" onclick="copyTok()">复制</button></div>
    <div style="overflow:auto"><table id="tt2"><thead><tr><th>ID</th><th>名称</th><th>范围</th><th>状态</th><th>到期</th><th>剩余</th><th style="text-align:right">操作</th></tr></thead><tbody></tbody></table></div>
    <div id="tm" class="msg err" style="display:block;min-height:18px;margin-top:6px"></div>
  </div>

  <div class="card">
    <h2>最近审计 <span class="hint">最近 50 条，含失败记录</span> <span class="spacer"></span><button class="ghost sm" onclick="loadAudit()">刷新</button></h2>
    <div id="au" class="log"></div>
  </div>
</main>
<script>
const E=id=>document.getElementById(id);
const H=()=>({'Content-Type':'application/json','X-Requested-With':'repo-cache-admin'});
const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
function fmtBytes(n){n=Number(n)||0;if(n<1024)return n+' B';if(n<1048576)return (n/1024).toFixed(1)+' KB';if(n<1073741824)return (n/1048576).toFixed(1)+' MB';return (n/1073741824).toFixed(2)+' GB'}
function fmtDur(s){const d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);return d?d+' 天 '+h+' 时':(h?h+' 时 '+m+' 分':m+' 分')}
function fmtTs(t){if(!t)return '—';const d=new Date(t*1000);const p=n=>String(n).padStart(2,'0');return d.getFullYear()+'-'+p(d.getMonth()+1)+'-'+p(d.getDate())+' '+p(d.getHours())+':'+p(d.getMinutes())}
function fmtTtl(m){return Number(m)===0?'永久':(m>=1440?(m/1440)+' 天':m+' 分钟')}
async function api(p,o){
  const r=await fetch('api/v1/'+p,Object.assign({headers:H(),credentials:'same-origin'},o||{}));
  let j={};try{j=await r.json()}catch(e){}
  if(r.status===401){showLogin();throw new Error('未登录或会话已过期')}
  if(!j.ok)throw new Error((j.error&&j.error.message)||('HTTP '+r.status));
  return j.data;
}
function showLogin(){E('loginview').style.display='';E('app').style.display='none';['who','rec','chbtn','lgbtn'].forEach(i=>E(i).style.display='none')}
function showApp(){E('loginview').style.display='none';E('app').style.display='';E('who').style.display='';E('rec').style.display='';E('chbtn').style.display='';E('lgbtn').style.display=''}
async function login(){
  const m=E('lm');m.textContent='';
  const r=await fetch('api/v1/sessions',{method:'POST',headers:H(),body:JSON.stringify({password:E('pw').value})});
  let j={};try{j=await r.json()}catch(e){}
  if(j.ok){E('pw').value='';boot()}else{m.textContent=(j.error&&j.error.message)||'登录失败'}
}
E('pw').addEventListener('keydown',e=>{if(e.key==='Enter')login()});
async function logout(){try{await fetch('api/v1/sessions',{method:'DELETE',headers:H(),credentials:'same-origin'})}catch(e){};location.reload()}
let S=null,TPL=[],HEALTH={},SS=null;
async function boot(){
  try{
    const [st,ss,cat,cfg,hc]=await Promise.all([api('status'),api('stats'),api('catalog'),api('settings'),api('upstreams/health')]);
    TPL=cat.templates||[];S=cfg.settings;SS=ss;
    HEALTH={};(hc.items||[]).forEach(h=>{HEALTH[h.channel+'|'+h.upstream]=h});
    showApp();renderStats(st,ss);renderChannels();renderGlobal();loadTok();loadAudit();
    setInterval(refreshAll,15000);
  }catch(e){showLogin()}
}
async function refreshAll(){
  try{
    const [st,ss]=await Promise.all([api('status'),api('stats')]);
    SS=ss;renderStats(st,ss);
    E('updated').textContent='更新于 '+new Date().toLocaleTimeString('zh-CN',{hour12:false});
  }catch(e){try{E('updated').textContent='刷新失败: '+(e&&e.message||e)}catch(_){}}
}
function renderStats(st,ss){
  const C=2*Math.PI*40;
  const rate=ss.hit_rate||0;
  E('h-rate').textContent=rate.toFixed(1)+'%';
  E('h-rate-sub').textContent=ss.totals.hit+' 命中 / '+(ss.totals.hit+ss.totals.miss)+' 次查询';
  E('ring').setAttribute('stroke-dashoffset',(C*(1-Math.min(100,rate)/100)).toFixed(1));
  E('h-obj').textContent=ss.cached.objects;
  const en=(ss.channels||[]).filter(c=>c.enabled).length;
  E('h-idx').textContent='启用 '+en+' / '+(ss.channels||[]).length+' 个通道 · 共 '+ss.cached.files+' 个缓存文件';
  const usedCh=(ss.channels||[]).filter(c=>c.objects>0).sort((a,b)=>b.objects-a.objects).slice(0,4);
  E('h-chan').innerHTML=usedCh.length?usedCh.map(c=>'<span class="pill cyan">'+esc(c.id)+' · '+c.objects+'</span>').join(''):'<span class="pill gray">暂无缓存对象</span>';
  E('h-used').textContent=fmtBytes(ss.cached.used_bytes);
  E('h-bar').style.width=Math.min(100,ss.cached.used_pct||0)+'%';
  E('h-used-sub').textContent='总上限 '+(ss.cached.max_size_mb>=1024?(ss.cached.max_size_mb/1024).toFixed(0)+' GB':ss.cached.max_size_mb+' MB')+' · 已用 '+(ss.cached.used_pct||0)+'%';
  E('h-saved').textContent=fmtBytes(ss.saved_bytes);
  E('h-saved-sub').textContent='命中 '+ss.totals.hit+' 次 · 回源 '+ss.totals.miss+' 次';
  const ng=st.nginx.running;
  E('h-svc').innerHTML='<span class="pill '+(ng?'ok':'err')+'"><span class="dot"></span>'+(ng?'nginx 运行中':'nginx 已停止')+'</span> <span class="pill gray">'+esc(st.build.build_id||'dev')+' · '+esc(String(st.build.commit||'').slice(0,10))+' · 已运行 '+fmtDur(st.uptime_sec)+'</span>';
  const s=ss.series||[];
  const max=Math.max(1,...s.map(x=>x.hit+x.miss));
  const W=640,Hh=170,pad=18,bw=W/s.length;
  let bars='';
  s.forEach((x,i)=>{
    const bx=i*bw+pad*0.15, ww=bw*0.7;
    let y=Hh-pad;
    const seg=(v,col)=>{if(v<=0)return;const h=v/max*(Hh-pad*2);y-=h;bars+='<rect x="'+bx.toFixed(1)+'" y="'+y.toFixed(1)+'" width="'+ww.toFixed(1)+'" height="'+h.toFixed(1)+'" rx="2" fill="'+col+'"><title>'+x.h+'时 命中'+x.hit+' 回源'+x.miss+'</title></rect>';};
    seg(x.miss,'#f59e0b');seg(x.hit,'#22d3ee');
  });
  let grid='';
  for(let g=0;g<=2;g++){const gy=pad+g*(Hh-pad*2)/2;grid+='<line x1="'+pad+'" x2="'+(W-pad)+'" y1="'+gy+'" y2="'+gy+'" stroke="rgba(130,150,220,.12)" stroke-dasharray="3 4"/>';}
  let labels='';
  s.forEach((x,i)=>{if(i%4===0||i===s.length-1){labels+='<text x="'+(i*bw+pad*0.15+bw*0.35).toFixed(1)+'" y="'+(Hh-4)+'" fill="#7c8db5" font-size="10" text-anchor="middle">'+x.h+'</text>';}});
  E('chart-hours').innerHTML='<svg class="chart" viewBox="0 0 '+W+' '+Hh+'">'+grid+bars+labels+'</svg>';
  const chs=(ss.channels||[]).filter(c=>c.used_bytes>0||c.objects>0).sort((a,b)=>(b.used_bytes-a.used_bytes)||(b.objects-a.objects)).slice(0,10);
  if(!chs.length){E('chart-chan').innerHTML='<div class="empty">还没有缓存任何对象</div>'}
  else{
    const mx=Math.max(1,...chs.map(c=>c.used_bytes||c.objects));
    E('chart-chan').innerHTML=chs.map(c=>{const v=c.used_bytes||c.objects;return '<div class="hbar"><span class="lbl" title="'+esc(c.label)+'">'+esc(c.id)+'</span><div class="trk"><div class="fil" style="width:'+Math.max(4,v/mx*100)+'%"></div></div><span class="val">'+fmtBytes(c.used_bytes)+'</span></div>'}).join('');
  }
  const tb=E('top-table').querySelector('tbody');
  if(!ss.top||!ss.top.length){tb.innerHTML='<tr><td colspan="5" class="empty">还没有缓存记录，拉一个包试试</td></tr>'}
  else{tb.innerHTML=ss.top.map((t,i)=>'<tr><td><span class="rank">'+(i+1)+'</span></td><td class="mono" title="'+esc(t.uri)+'">'+esc(t.name)+'</td><td><span class="pill gray">'+esc(t.channel||'')+'</span></td><td>'+t.hits+'</td><td>'+fmtBytes(t.size)+'</td></tr>').join('')}
}
function chHealth(ch){
  const items=(ch.upstreams||[]).map(u=>{
    const h=HEALTH[ch.id+'|'+u];
    if(!h)return '<span class="pill gray" title="'+esc(u)+'">'+esc(u.replace(/^https?:\\/\\//,''))+' · 未探测</span>';
    const cls=h.ok?'ok':'err';
    const txt=esc(u.replace(/^https?:\\/\\//,''))+' · '+(h.ok?(h.latency_ms+'ms'):('失败 '+(h.fails||1)+' 次'));
    return '<span class="pill '+cls+'" title="'+esc(u+' | '+(h.detail||'')+' | 检查于 '+fmtTs(h.last_check))+'">'+txt+'</span>';
  });
  return items.join(' ');
}
function chStat(cid){
  const c=((SS&&SS.channels)||[]).find(x=>x.id===cid);
  if(!c)return '无统计';
  return c.objects+' 对象 · '+fmtBytes(c.used_bytes)+' · 命中 '+c.hit_rate+'% · 请求 '+c.req;
}
function snippetHtml(ch){
  const t=TPL.find(x=>x.id===ch.id);
  let out='<div class="sub" style="font-size:12px;color:var(--muted)">客户端地址：<span class="mono">'+esc(location.origin+ch.prefix)+'</span></div>';
  if(t&&t.desc)out='<div class="sub" style="font-size:12px;color:var(--muted)">'+esc(t.desc)+'</div>'+out;
  if(t&&t.snippets&&t.snippets.length){
    t.snippets.forEach((sn,i)=>{
      const txt=sn[1].replace(/\\{BASE\\}/g,location.origin);
      out+='<div style="margin-top:8px"><div class="row" style="justify-content:space-between"><label style="margin:0">'+esc(sn[0])+'</label><button class="ghost sm" onclick="copyPre(\\'sn-'+ch.id+'-'+i+'\\')">复制</button></div><pre class="json" id="sn-'+ch.id+'-'+i+'">'+esc(txt)+'</pre></div>';
    });
  }
  return out;
}
function copyPre(id){const el=E(id);if(!el)return;const t=el.textContent;if(navigator.clipboard)navigator.clipboard.writeText(t)}
function renderChannels(){
  if(!S)return;
  const sel=E('tplsel');
  const have={};(S.channels||[]).forEach(c=>have[c.id]=1);
  sel.innerHTML=TPL.map(t=>'<option value="'+t.id+'"'+(have[t.id]?' disabled':'')+'>'+esc(t.label)+' ('+esc(t.prefix)+')'+(have[t.id]?' · 已添加':'')+'</option>').join('');
  const box=E('chlist');
  if(!S.channels||!S.channels.length){box.innerHTML='<div class="empty">还没有通道，从上方选择一个模板添加</div>';return}
  box.innerHTML=S.channels.map(ch=>{
    const id=ch.id;
    const upStr=(ch.upstreams||[]).join(String.fromCharCode(10));
    return '<div style="border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin-bottom:12px;background:rgba(10,16,36,.45)">'+
      '<div class="row" style="justify-content:space-between">'+
        '<div class="row">'+
          '<input type="checkbox" id="f-en-'+id+'" '+(ch.enabled?'checked':'')+' style="width:auto" onchange="toggleCh(\\''+id+'\\',this.checked)">'+
          '<b>'+esc(ch.label)+'</b>'+
          '<span class="pill cyan mono">'+esc(ch.prefix)+'</span>'+
          '<span class="pill gray">'+esc(id)+'</span>'+
          (ch.rewrite&&ch.rewrite!=='none'?'<span class="pill">rewrite:'+esc(ch.rewrite)+'</span>':'')+
          (ch.quota_mb>0?'<span class="pill warn">配额 '+ch.quota_mb+' MB</span>':'')+
        '</div>'+
        '<div class="row">'+
          '<span class="pill gray" id="st-'+id+'">'+esc(chStat(id))+'</span>'+
          '<button class="ghost sm" onclick="probeCh(\\''+id+'\\')">探测上游</button>'+
          '<button class="ghost sm" onclick="purgeCh(\\''+id+'\\')">清空本通道</button>'+
          '<button class="ghost sm danger" onclick="delCh(\\''+id+'\\')">删除</button>'+
        '</div>'+
      '</div>'+
      '<div class="chips" id="hp-'+id+'">'+chHealth(ch)+'</div>'+
      '<details><summary>编辑上游、TTL 规则与客户端配置</summary>'+
        '<div class="grid4" style="margin-top:12px">'+
          '<div class="field"><label>名称 label</label><input id="f-label-'+id+'" value="'+esc(ch.label)+'"></div>'+
          '<div class="field"><label>本地前缀 prefix</label><input id="f-prefix-'+id+'" value="'+esc(ch.prefix)+'"></div>'+
          '<div class="field"><label>包文件 TTL（分钟，0=永久）</label><input id="f-attl-'+id+'" type="number" min="0" value="'+(ch.artifact_ttl_minutes||0)+'"></div>'+
          '<div class="field"><label>本通道配额 MB（0=用全局上限）</label><input id="f-quota-'+id+'" type="number" min="0" value="'+(ch.quota_mb||0)+'"></div>'+
        '</div>'+
        '<div class="field"><label>上游源（每行一个完整基址，按顺序主备切换；失败/超时/404 自动跳到下一个）</label><textarea id="f-up-'+id+'" rows="3">'+esc(upStr)+'</textarea></div>'+
        '<div class="grid4">'+
          '<div class="field"><label>元数据 TTL（分钟，0=永久）</label><input id="f-mttl-'+id+'" type="number" min="0" value="'+(ch.meta_ttl_minutes||0)+'"></div>'+
          '<div class="field"><label>健康探测路径 probe_path</label><input id="f-probe-'+id+'" value="'+esc(ch.probe_path||'')+'" placeholder="/dists/bookworm/InRelease"></div>'+
          '<div class="field"><label>响应改写 rewrite</label><select id="f-rw-'+id+'">'+['none','pypi','npm','cargo-index','nuget'].map(r=>'<option value="'+r+'"'+(ch.rewrite===r?' selected':'')+'>'+r+'</option>').join('')+'</select></div>'+
          '<div class="field"><label>元数据正则（命中用元数据 TTL，其余用包 TTL）</label><input id="f-mp-'+id+'" value="'+esc(ch.meta_pattern||'')+'"></div>'+
        '</div>'+
        '<div class="row"><button class="sm" onclick="saveCh(\\''+id+'\\')">保存通道</button><span id="cm-'+id+'" class="msg" style="color:var(--muted)">修改后需点保存，nginx 热加载生效</span></div>'+
        snippetHtml(ch)+
      '</details>'+
    '</div>';
  }).join('');
}
function readCh(id){
  const ch=Object.assign({},S.channels.find(x=>x.id===id));
  ch.label=E('f-label-'+id).value.trim()||id;
  ch.prefix=E('f-prefix-'+id).value.trim();
  ch.artifact_ttl_minutes=Number(E('f-attl-'+id).value)||0;
  ch.quota_mb=Number(E('f-quota-'+id).value)||0;
  ch.meta_ttl_minutes=Number(E('f-mttl-'+id).value)||0;
  ch.probe_path=E('f-probe-'+id).value.trim();
  ch.rewrite=E('f-rw-'+id).value;
  ch.meta_pattern=E('f-mp-'+id).value.trim();
  ch.upstreams=E('f-up-'+id).value.split(/\\r?\\n/).map(x=>x.trim()).filter(x=>x);
  ch.enabled=E('f-en-'+id).checked;
  return ch;
}
async function putSettings(newS,okmsg){
  const d=await api('settings',{method:'PUT',body:JSON.stringify({settings:newS})});
  S=d.settings;renderChannels();renderGlobal();
  if(okmsg)E('chmsg').className='msg ok',E('chmsg').textContent=okmsg+'（rev '+d.rev+'）';
  await refreshAll();
}
async function saveCh(id){
  try{const ch=readCh(id);const ns=JSON.parse(JSON.stringify(S));ns.channels=ns.channels.map(x=>x.id===id?ch:x);await putSettings(ns,'通道 '+id+' 已保存')}
  catch(e){E('chmsg').className='msg err';E('chmsg').textContent=e.message}
}
async function toggleCh(id,en){
  try{const ns=JSON.parse(JSON.stringify(S));ns.channels=ns.channels.map(x=>x.id===id?Object.assign({},x,{enabled:en}):x);await putSettings(ns,'通道 '+id+(en?' 已启用':' 已停用'))}
  catch(e){E('chmsg').className='msg err';E('chmsg').textContent=e.message}
}
async function delCh(id){
  if(!confirm('删除通道 '+id+'？其已缓存文件不再对外提供，可稍后清空缓存。'))return;
  try{const ns=JSON.parse(JSON.stringify(S));ns.channels=ns.channels.filter(x=>x.id!==id);await putSettings(ns,'通道 '+id+' 已删除')}
  catch(e){E('chmsg').className='msg err';E('chmsg').textContent=e.message}
}
async function addTpl(){
  const id=E('tplsel').value;if(!id)return;
  const t=TPL.find(x=>x.id===id);if(!t)return;
  if(S.channels.some(x=>x.id===id)){E('chmsg').className='msg err';E('chmsg').textContent='该通道已存在';return}
  const ch={id:t.id,label:t.label,enabled:true,prefix:t.prefix,upstreams:t.upstreams.slice(),meta_pattern:t.meta_pattern,meta_ttl_minutes:t.meta_ttl_minutes,artifact_ttl_minutes:t.artifact_ttl_minutes,rewrite:t.rewrite,quota_mb:t.quota_mb,probe_path:t.probe_path};
  try{const ns=JSON.parse(JSON.stringify(S));ns.channels.push(ch);await putSettings(ns,'已添加通道 '+id)}
  catch(e){E('chmsg').className='msg err';E('chmsg').textContent=e.message}
}
async function probeCh(id){
  E('chmsg').className='msg';E('chmsg').textContent='正在探测 '+id+' …';
  try{
    const d=await api('upstreams/probe',{method:'POST',body:JSON.stringify({channel:id})});
    const hc=await api('upstreams/health');HEALTH={};(hc.items||[]).forEach(h=>{HEALTH[h.channel+'|'+h.upstream]=h});
    const ch=S.channels.find(x=>x.id===id);if(ch){const el=E('hp-'+id);if(el)el.innerHTML=chHealth(ch)}
    const ok=(d.results||[]).filter(r=>r.ok).length;
    E('chmsg').className=ok?'msg ok':'msg err';E('chmsg').textContent=id+' 探测完成：'+ok+'/'+(d.results||[]).length+' 个上游可用';
  }catch(e){E('chmsg').className='msg err';E('chmsg').textContent=e.message}
}
async function purgeCh(id){
  if(!confirm('确认清空通道 '+id+' 的缓存？'))return;
  try{const d=await api('cache/purge',{method:'POST',body:JSON.stringify({channel:id})});E('chmsg').className='msg ok';E('chmsg').textContent='已删除 '+d.removed_files+' 个文件，释放 '+fmtBytes(d.freed_bytes);await refreshAll()}
  catch(e){E('chmsg').className='msg err';E('chmsg').textContent=e.message}
}
function renderGlobal(){
  if(!S)return;
  E('c-max').value=S.cache.max_size_mb;E('c-ina').value=S.cache.inactive_days;
  E('rawcfg').textContent=JSON.stringify(S,null,2);
}
async function reloadCfg(){
  try{const cfg=await api('settings');S=cfg.settings;renderChannels();renderGlobal();await refreshAll();E('chmsg').className='msg ok';E('chmsg').textContent='已重新读取配置'}
  catch(e){E('chmsg').className='msg err';E('chmsg').textContent=e.message}
}
async function saveGlobal(){
  const m=E('cm2');m.className='msg';m.textContent='';
  const ns=JSON.parse(JSON.stringify(S));
  ns.cache={max_size_mb:Number(E('c-max').value),inactive_days:Number(E('c-ina').value)};
  try{await putSettings(ns,'全局设置已保存');m.className='msg ok';m.textContent='已保存'}
  catch(e){m.className='msg err';m.textContent=e.message}
}
function exportCfg(){
  const blob=new Blob([JSON.stringify(S,null,2)],{type:'application/json'});
  const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download='repo-cache-settings.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000);
}
async function importCfg(){
  const m=E('im');m.className='msg';m.textContent='';
  try{const obj=JSON.parse(E('impcfg').value);await putSettings(obj,'已导入配置');m.className='msg ok';m.textContent='导入成功';E('impcfg').value=''}
  catch(e){m.className='msg err';m.textContent='导入失败: '+e.message}
}
async function purge(){
  if(!confirm('确认清空全部缓存？'))return;
  const m=E('pm');m.className='msg';m.textContent='';
  try{const d=await api('cache/purge',{method:'POST',body:'{}'});m.className='msg ok';m.textContent='已删除 '+d.removed_files+' 个文件，释放 '+fmtBytes(d.freed_bytes);await refreshAll()}
  catch(e){m.className='msg err';m.textContent=e.message}
}
let TOK='';
function copyTok(){if(!TOK)return;if(navigator.clipboard)navigator.clipboard.writeText(TOK);const b=event.target;b.textContent='已复制';setTimeout(()=>b.textContent='复制',1200)}
async function loadTok(){
  try{
    const d=await api('tokens');const tb=E('tt2').querySelector('tbody');tb.innerHTML='';
    if(!d.tokens.length){tb.innerHTML='<tr><td colspan="7" class="empty">还没有令牌</td></tr>';return}
    for(const t of d.tokens){
      const cls=t.status==='active'?'ok':(t.status==='expired'?'warn':'gray');
      const rem=t.status==='active'?t.expires_in_days+' 天':'—';
      const acts=(t.status==='active'?'<button class="ghost sm" onclick="ext(\\''+t.id+'\\')">续期</button> <button class="ghost sm danger" onclick="revok(\\''+t.id+'\\')">作废</button> ':'')
        +(t.status==='revoked'?'<button class="ghost sm danger" onclick="del(\\''+t.id+'\\')">删除</button>':'');
      const tr=document.createElement('tr');
      tr.innerHTML='<td class="mono">'+esc(t.id)+'</td><td>'+esc(t.name)+'</td><td>'+t.scopes.map(s=>'<span class="pill gray" style="margin-right:4px">'+esc(s)+'</span>').join('')+'</td>'+
        '<td><span class="pill '+cls+'">'+esc(t.status)+'</span></td><td class="mono">'+fmtTs(t.expires_at)+'</td><td>'+rem+'</td><td style="text-align:right;white-space:nowrap">'+acts+'</td>';
      tb.appendChild(tr);
    }
  }catch(e){E('tm').textContent=e.message}
}
async function newTok(){
  const m=E('tm');m.className='msg err';m.textContent='';
  try{
    const d=await api('tokens',{method:'POST',body:JSON.stringify({name:E('tn').value||'token',scopes:[E('ts').value],ttl_days:Number(E('tt').value)})});
    TOK=d.token;E('toktext').textContent=d.token;E('tokbox').style.display='flex';E('tn').value='';
    await loadTok();
  }catch(e){m.textContent=e.message}
}
async function revok(id){if(!confirm('作废令牌 '+id+'？作废后立即失效，记录保留。'))return;E('tm').textContent='';try{await api('tokens/'+id+'/revoke',{method:'POST',body:'{}'});await loadTok();await loadAudit()}catch(e){E('tm').textContent=e.message}}
async function ext(id){E('tm').textContent='';try{await api('tokens/'+id+'/extend',{method:'POST',body:JSON.stringify({days:90})});await loadTok()}catch(e){E('tm').textContent=e.message}}
async function del(id){if(!confirm('删除已作废的令牌 '+id+'？'))return;E('tm').textContent='';try{await api('tokens/'+id,{method:'DELETE'});await loadTok();await loadAudit()}catch(e){E('tm').textContent=e.message}}
async function chpw(){
  const o=prompt('请输入旧密码');if(o===null)return;
  const n=prompt('请输入新密码（至少 8 位）');if(!n)return;
  try{await api('password',{method:'POST',body:JSON.stringify({old_password:o,new_password:n})});alert('密码已修改，其他会话已全部失效')}catch(e){alert(e.message)}
}
async function loadAudit(){
  try{
    const d=await api('audit?limit=50');const box=E('au');
    if(!d.records.length){box.innerHTML='<div class="empty">暂无记录</div>';return}
    box.innerHTML=d.records.slice().reverse().map(r=>'<div class="r"><span class="t">'+esc(r.ts)+'</span><span>'+esc(r.actor_type)+' · '+esc(r.actor_id)+'</span><span><b>'+esc(r.action)+'</b> <span style="color:var(--muted)">'+esc(r.result)+'</span> '+(r.detail?'<span style="color:var(--muted)">'+esc(r.detail)+'</span>':'')+'</span><span class="a">'+esc(r.caller_ip)+'</span></div>').join('');
  }catch(e){}
}
boot();
</script>""".replace("%%LOGO%%", _LOGO), "")

if __name__ == "__main__":
    sys.exit(main())