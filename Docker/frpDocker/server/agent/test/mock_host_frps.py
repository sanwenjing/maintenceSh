#!/usr/bin/env python3
# 假 Host 后台（frps 侧）：按剧本回 frps_state
import json
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs

LOG = "/tmp/mock_frps.log"
n = 0


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        global n
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        q = {k: v[0] for k, v in parse_qs(raw).items()}
        rec = {"t": int(time.time()), "key": self.headers.get("X-Api-Key")}
        rec.update(q)
        with open(LOG, "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

        if q.get("action") == "frps_state":
            n += 1
            out = {"success": 1, "msg": "ok", "rev": 1, "config": None, "actions": []}
            if n == 1:
                # 第一次：换 token + 扩端口池，要求 reload
                out.update(rev=1, actions=["reload"],
                           config={"token": "newtok", "allow_ports": "16000-16024", "tls": 0})
            elif n == 3:
                # 第三次：强制 TLS
                out.update(rev=2, actions=["reload"], config={"tls": 1})
            else:
                out.update(rev=2 if n > 3 else 1)
            self.reply(out)
        else:
            self.reply({"success": 0, "msg": "unknown", "code": 400})

    def reply(self, obj):
        b = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)


class S(ThreadingMixIn, HTTPServer):
    daemon_threads = True


S(("127.0.0.1", 18098), H).serve_forever()
