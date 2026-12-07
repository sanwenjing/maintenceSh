package main

import (
	"strings"
	"testing"
)

func TestRenderTOMLRootKeysBeforeProxies(t *testing.T) {
	d := desired{
		Server: serverCfg{Addr: "frp.example.com", Port: 7000, Token: "abc", TLS: 1},
		Proxies: []proxyCfg{
			{Name: "sip", Type: "tcp", LocalIP: "127.0.0.1", LocalPort: 5060, RemotePort: 16000},
		},
	}
	if err := validate(&d); err != nil {
		t.Fatalf("validate: %v", err)
	}
	out := renderTOML(d, options{webPort: 7400, logLevel: "info"})

	if !strings.Contains(out, `serverAddr = "frp.example.com"`) {
		t.Fatalf("缺少 serverAddr:\n%s", out)
	}
	if strings.Contains(out, "__SERVER_ADDR__") {
		t.Fatalf("占位符没替换")
	}
	// 根级键不能出现在 [[proxies]] 之后，否则会被归到数组表里
	if i := strings.Index(out, "[[proxies]]"); i >= 0 {
		if strings.Contains(out[i:], "transport.tls.enable") {
			t.Fatalf("根级键落到了 [[proxies]] 之后")
		}
	}
	// 不启用 store：配置文件是唯一来源
	if strings.Contains(out, "[store]") {
		t.Fatalf("不应该再出现 store")
	}
}

func TestValidateRejects(t *testing.T) {
	cases := []desired{
		{Server: serverCfg{Addr: "", Port: 7000}},
		{Server: serverCfg{Addr: "a", Port: 0}},
		{Server: serverCfg{Addr: "a", Port: 7000}, Proxies: []proxyCfg{{Name: "a b", LocalPort: 1, RemotePort: 2}}},
		{Server: serverCfg{Addr: "a", Port: 7000}, Proxies: []proxyCfg{{Name: "x", LocalPort: 0, RemotePort: 2}}},
		{Server: serverCfg{Addr: "a", Port: 7000}, Proxies: []proxyCfg{{Name: "x", Type: "http", LocalPort: 1, RemotePort: 2}}},
		{Server: serverCfg{Addr: "a", Port: 7000}, Proxies: []proxyCfg{
			{Name: "dup", LocalPort: 1, RemotePort: 2},
			{Name: "dup", LocalPort: 3, RemotePort: 4},
		}},
	}
	for i, d := range cases {
		if err := validate(&d); err == nil {
			t.Fatalf("第 %d 个非法用例没被拦下", i)
		}
	}
}

func TestQuoteTOML(t *testing.T) {
	got := quoteTOML(`a"b\c`)
	if got != `"a\"b\\c"` {
		t.Fatalf("转义不对: %s", got)
	}
}

func TestRingSince(t *testing.T) {
	r := newRing(3)
	for i := 0; i < 5; i++ {
		r.add(logLine{Level: "info", Msg: "line"})
	}
	lines, next := r.since(0, 10)
	if len(lines) != 3 {
		t.Fatalf("环形缓冲应只留 3 行，实得 %d", len(lines))
	}
	if next != 5 {
		t.Fatalf("cursor 应为 5，实得 %d", next)
	}
	lines2, _ := r.since(next, 10)
	if len(lines2) != 0 {
		t.Fatalf("游标之后不应再有行")
	}
}
