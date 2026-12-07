#!/usr/bin/env python3
# 假 Host 后台：按剧本回 frp_state，记录 agent 发来的一切
import json, time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs

LOG = "/tmp/mock_host.log"
n_tick = 0
SERVER = {"addr": "127.0.0.1", "port": 17000, "token": "tok123", "tls": 1}


def proxies(*items):
    return [{"name": n, "type": "tcp", "local_ip": "127.0.0.1",
             "local_port": lp, "remote_port": rp} for n, lp, rp in items]


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        global n_tick
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        q = {k: v[0] for k, v in parse_qs(raw).items()}
        rec = {"t": int(time.time()), "key": self.headers.get("X-Api-Key")}
        rec.update(q)
        with open(LOG, "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

        action = q.get("action")
        if action == "frp_state":
            n_tick += 1
            out = {"success": 1, "msg": "ok", "rev": 1, "config": None, "actions": []}
            if n_tick == 1:      # 首次下发：一条隧道
                out.update(rev=1, actions=["apply"],
                           config={"server": SERVER, "proxies": proxies(("sshd", 22, 17001))})
            elif n_tick == 2:    # 加一条：应走热加载
                out.update(rev=2, actions=["apply"],
                           config={"server": SERVER, "proxies": proxies(("sshd", 22, 17001), ("http2", 80, 17002))})
            elif n_tick == 3:    # 删一条：应走重启
                out.update(rev=3, actions=["apply"],
                           config={"server": SERVER, "proxies": proxies(("sshd", 22, 17001))})
            elif n_tick == 4:    # 中心要日志
                out.update(rev=3, log_request={"token": "lt_test", "cursor": "0", "limit": 200})
            elif n_tick == 5:    # 故意给错 token：应回滚且不重试
                bad = dict(SERVER); bad["token"] = "wrong-token"
                out.update(rev=4, actions=["apply", "restart"],
                           config={"server": bad, "proxies": proxies(("sshd", 22, 17001))})
            else:
                out.update(rev=4)
            self.reply(out)
        elif action in ("frp_result", "frp_logs"):
            self.reply({"success": 1, "msg": "ok"})
        else:
            self.reply({"success": 0, "msg": "unknown action", "code": 400})

    def reply(self, obj):
        b = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)


HTTPServer(("127.0.0.1", 18099), H).serve_forever()
