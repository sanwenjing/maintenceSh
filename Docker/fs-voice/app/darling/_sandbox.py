# -*- coding: utf-8 -*-
"""子进程里的沙箱壳子。被 coder.run 用 python -I 拉起来，不对外。

职责只有三件：
  1. 装 sys.addaudithook —— open / socket / subprocess 每次真实动作都拦一遍；
  2. exec 用户代码，stdout 收进内存（不让它直接喷到父进程）；
  3. 把 out/err/touched/blocked 写成 JSON 给父进程。

为什么不直接用 RestrictedPython：审计钩子是解释器级别，任何"代码里绕过去"的
写法最后都得经过它；语法级的限制反而挡不住 `open` 这种正常函数。
"""
import json
import os
import re
import sys

# 这个文件是以 __main__ 起的子进程，包内相对导入用不上：IPv4 优先只能自己装一遍。
# 不装的话，DNS 先给 IPv6，本机 IPv6 没路由，每次连接都要干等到超时。
try:
    import socket as _sk
    _fo = _sk.getaddrinfo

    def _v4(host, port, family=0, type=0, proto=0, flags=0):
        res = _fo(host, port, family, type, proto, flags)
        if family in (0, _sk.AF_UNSPEC):
            try:
                res = sorted(res, key=lambda r: 0 if r[0] == _sk.AF_INET else 1)
            except Exception:
                pass
        return res

    _sk.getaddrinfo = _v4
except Exception:
    pass
import traceback

POLICY = {}
TOUCHED = []
BLOCKED = []

READ_OK_PREFIX = ("/usr/lib/python", "/usr/lib/lib", "/usr/share/zoneinfo",
                  "/usr/lib/", "/lib/")
APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _under(path, roots):
    p = os.path.realpath(path)
    for r in roots:
        r = os.path.realpath(r)
        if p == r or p.startswith(r + os.sep):
            return True
    return False


def _host_ok(host, rule):
    """rule 支持 192.168.*（网段前缀）/ *.example.com / 精确域名"""
    host = host.lower()
    rule = rule.lower()
    if rule == "*":
        return True
    if rule.endswith(".*"):
        return host.startswith(rule[:-1])
    if rule.startswith("*."):
        return host.endswith(rule[1:]) or host == rule[2:]
    if "*" in rule:
        rx = "^" + re.escape(rule).replace(r"\*", ".*") + "$"
        return re.match(rx, host) is not None
    return host == rule or host.endswith("." + rule)


def _check_net(host):
    if not POLICY.get("allow_net"):
        BLOCKED.append("连 %s" % host)
        raise PermissionError("这轮没开网络：%s" % host)
    hosts = [h for h in POLICY.get("hosts", []) if h]
    if hosts and not any(_host_ok(host, h) for h in hosts):
        BLOCKED.append("连 %s" % host)
        raise PermissionError("不在白名单里：%s" % host)
    TOUCHED.append("net:" + host)


def _hook(event, args):
    try:
        if event == "open":
            path, mode = args[0], args[1] or "r"
            if isinstance(path, int):        # fd 直接放过，那是标准流
                return
            p = str(path)
            write = any(c in mode for c in ("w", "a", "x", "+"))
            if write:
                ok = (POLICY.get("allow_write_outside")
                      or _under(p, [POLICY.get("workspace") or ""])
                      or _under(p, POLICY.get("roots", [])))
                if not ok:
                    BLOCKED.append("写 %s" % p)
                    raise PermissionError("不许写这个位置：%s" % p)
            else:
                # 读：不设限，只记账（本机就是自己的机器，读不坏东西）
                if os.path.realpath(p).startswith(APP_DIR):
                    return          # 读自己的源码拼栈，不算用户动作
            TOUCHED.append(("write:" if write else "read:") + p)
        elif event == "socket.getaddrinfo":
            _check_net(str(args[0]))
        elif event == "socket.connect":
            a = args[1]
            _check_net(str(a[0]) if isinstance(a, tuple) else str(a))

        elif event in ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn",
                       "os.fork", "os.forkpty", "os.spawn"):
            BLOCKED.append("起子进程")
            raise PermissionError("不许在沙箱里起子进程")
    except PermissionError:
        raise
    except Exception:
        # 钩子里自己出错不能把解释器带崩
        pass


def main():
    global POLICY
    polf, codef, resf = sys.argv[1], sys.argv[2], sys.argv[3]
    with open(polf, encoding="utf-8") as f:
        POLICY = json.load(f)

    import io
    buf = io.StringIO()
    err = ""
    error = None

    # 先把自己的代码读进内存，再装钩子——钩子一装上，连这个临时文件都不许读
    code = open(codef, encoding="utf-8").read()
    sys.addaudithook(_hook)
    g = {"__name__": "__main__", "__doc__": None}
    old = sys.stdout
    sys.stdout = buf
    try:
        exec(compile(code, "<你的代码>", "exec"), g)
    except BaseException as e:
        error = "%s: %s" % (type(e).__name__, e)
        err = traceback.format_exc()[-800:]
    finally:
        sys.stdout = old

    with open(resf, "w", encoding="utf-8") as f:
        json.dump({"out": buf.getvalue(), "err": err, "error": error,
                   "touched": TOUCHED, "blocked": BLOCKED}, f, ensure_ascii=False)


if __name__ == "__main__":
    main()
