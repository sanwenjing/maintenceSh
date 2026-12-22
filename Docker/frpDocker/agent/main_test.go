package main

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestFirstVersionToken(t *testing.T) {
	cases := map[string]string{
		"0.69.1\n":                 "0.69.1",
		"frpc version 0.69.1\n":    "0.69.1",
		"v0.69.1\n":                "0.69.1",
		"":                         "",
		"command not found\n":      "",
	}
	for in, want := range cases {
		if got := firstVersionToken(in); got != want {
			t.Fatalf("firstVersionToken(%q) = %q，期望 %q", in, got, want)
		}
	}
}

func TestBuildInfoParses(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "build.json")
	raw := `{
  "agent": "0.2.0",
  "frpc": "0.69.1",
  "image": "repo.local.com/alpine-frp:1.0.0",
  "image_version": "1.0.0",
  "build_commit": "a1b2c3d",
  "built_at": "2026-12-13T14:22:31+08:00",
  "arch": "armv7"
}`
	if err := os.WriteFile(p, []byte(raw), 0o644); err != nil {
		t.Fatal(err)
	}
	os.Setenv("FRP_BUILD_INFO", p)
	resetBuildInfoCache()
	bi := loadBuildInfo()
	if bi.Agent != "0.2.0" || bi.Frp != "0.69.1" || bi.ImageVersion != "1.0.0" {
		t.Fatalf("解析结果不对: %+v", bi)
	}
	if bi.Image != "repo.local.com/alpine-frp:1.0.0" || bi.BuildCommit != "a1b2c3d" {
		t.Fatalf("镜像/commit 不对: %+v", bi)
	}
	if bi.Arch != "armv7" {
		t.Fatalf("arch 解析不对: %+v", bi)
	}
}

// 文件缺失必须留空字符串，不能退化成 unknown，更不能让调用方崩
func TestBuildInfoMissingLeavesEmpty(t *testing.T) {
	os.Setenv("FRP_BUILD_INFO", filepath.Join(t.TempDir(), "nope.json"))
	resetBuildInfoCache()
	bi := loadBuildInfo()
	if bi.Image != "" || bi.Frp != "" || bi.ImageVersion != "" || bi.BuildCommit != "" || bi.BuiltAt != "" {
		t.Fatalf("缺文件时应全部为空: %+v", bi)
	}
}

// 坏 JSON 同理：留空，不 panic
func TestBuildInfoBrokenJSONLeavesEmpty(t *testing.T) {
	p := filepath.Join(t.TempDir(), "build.json")
	if err := os.WriteFile(p, []byte("{not json"), 0o644); err != nil {
		t.Fatal(err)
	}
	os.Setenv("FRP_BUILD_INFO", p)
	resetBuildInfoCache()
	if bi := loadBuildInfo(); bi.Image != "" {
		t.Fatalf("坏 JSON 应留空，实得 %+v", bi)
	}
}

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

// 主机名和容器 hostname 不一致也照常上报，由后台决定（不本地拦截）
func TestNewAgentReportsEvenIfHostnameDiffers(t *testing.T) {
	t.Setenv("FRP_API_URL", "http://127.0.0.1:1/hostadd.php")
	t.Setenv("FRP_API_KEY", "hk_test")
	t.Setenv("FRP_HOSTNAME", "definitely-not-the-container-hostname")
	t.Setenv("FRP_DATA_DIR", t.TempDir())
	t.Setenv("FRP_TOKEN", "tok")
	t.Setenv("FRP_SERVER_ADDR", "frp.example.com")
	t.Setenv("FRP_HEARTBEAT", "60")
	a, err := newAgent()
	if err != nil {
		t.Fatalf("newAgent: %v", err)
	}
	if a.api == nil {
		t.Fatalf("hostname 不一致不应拦截上报：a.api 为 nil")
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
