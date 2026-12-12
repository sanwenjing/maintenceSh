package main

import (
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
)

const sample = `# 打包端写的配置bindAddr = "0.0.0.0"
bindPort = 7000

auth.token = "inline-abc"

webServer.addr = "127.0.0.1"
webServer.port = 7500
webServer.user = "probe"
webServer.password = "probe123"

transport.tls.force = false

# 多行写的端口池
allowPorts = [
  { start = 16000, end = 16019 },
]

log.to = "/data/logs/frps.log"
log.level = "info"
`

func writeTmp(t *testing.T, content string) string {
	t.Helper()
	dir := t.TempDir()
	p := filepath.Join(dir, "frps.toml")
	if err := os.WriteFile(p, []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
	return p
}

func TestParseConf(t *testing.T) {
	c, err := loadConf(writeTmp(t, sample))
	if err != nil {
		t.Fatal(err)
	}
	if c.BindPort != 7000 || c.DashPort != 7500 {
		t.Fatalf("端口解析错: %d %d", c.BindPort, c.DashPort)
	}
	if c.DashUser != "probe" || c.DashPass != "probe123" {
		t.Fatalf("dashboard 账号解析错: %q %q", c.DashUser, c.DashPass)
	}
	if c.Token != "inline-abc" {
		t.Fatalf("内联 token 解析错: %q", c.Token)
	}
	if c.AllowPorts != "16000-16019" {
		t.Fatalf("多行 allowPorts 解析错: %q", c.AllowPorts)
	}
}

func TestSetTokenReplacesInline(t *testing.T) {
	p := writeTmp(t, sample)
	c, _ := loadConf(p)
	c.setToken("new-token")
	if err := c.save(); err != nil {
		t.Fatal(err)
	}
	out, _ := os.ReadFile(p)
	s := string(out)
	if strings.Contains(s, `auth.token =`) {
		t.Fatalf("内联 auth.token 没被去掉:\n%s", s)
	}
	if !strings.Contains(s, `auth.tokenSource.type = "file"`) || !strings.Contains(s, `auth.tokenSource.file.path = "/data/token"`) {
		t.Fatalf("没写入 tokenSource:\n%s", s)
	}
	if !strings.Contains(s, `bindPort = 7000`) {
		t.Fatalf("其他行不该动:\n%s", s)
	}
	c2, _ := loadConf(p)
	if c2.BindPort != 7000 || c2.DashUser != "probe" {
		t.Fatalf("重新解析后其他字段丢了: %+v", c2)
	}
}

func TestSetAllowPortsReplacesMultiLine(t *testing.T) {
	p := writeTmp(t, sample)
	c, _ := loadConf(p)
	c.setAllowPorts(16000, 16029)
	if err := c.save(); err != nil {
		t.Fatal(err)
	}
	out, _ := os.ReadFile(p)
	s := string(out)
	if strings.Count(s, "allowPorts") != 1 {
		t.Fatalf("allowPorts 应该只剩一段:\n%s", s)
	}
	if !strings.Contains(s, "allowPorts = [{ start = 16000, end = 16029 }]") {
		t.Fatalf("没写成单行新范围:\n%s", s)
	}
	if strings.Contains(s, "16019") {
		t.Fatalf("旧范围残留:\n%s", s)
	}
	c2, _ := loadConf(p)
	if c2.AllowPorts != "16000-16029" {
		t.Fatalf("重新解析范围错: %q", c2.AllowPorts)
	}
}

func TestSetAllowPortsWhenAbsent(t *testing.T) {
	body := "bindAddr = \"0.0.0.0\"\nbindPort = 7000\n\nlog.level = \"info\"\n"
	p := writeTmp(t, body)
	c, _ := loadConf(p)
	c.setAllowPorts(16000, 16019)
	_ = c.save()
	c2, _ := loadConf(p)
	if c2.AllowPorts != "16000-16019" || c2.BindPort != 7000 {
		t.Fatalf("插入失败: %+v", c2)
	}
}

func TestSetTLSForce(t *testing.T) {
	p := writeTmp(t, sample)
	c, _ := loadConf(p)
	c.setTLSForce(true)
	_ = c.save()
	c2, _ := loadConf(p)
	if !c2.TLSForce {
		t.Fatalf("tls.force 没改成 true")
	}
	c2.setTLSForce(false)
	_ = c2.save()
	c3, _ := loadConf(p)
	if c3.TLSForce {
		t.Fatalf("tls.force 没改回 false")
	}
}

func TestParseRange(t *testing.T) {
	if s, e, err := parseRange("16000-16019"); err != nil || s != 16000 || e != 16019 {
		t.Fatalf("正常区间解析错: %v %d %d", err, s, e)
	}
	for _, bad := range []string{"", "16000", "16000-", "a-b", "16019-16000", "0-10", "16000-70000"} {
		if _, _, err := parseRange(bad); err == nil {
			t.Fatalf("%q 应该被判非法", bad)
		}
	}
}

func TestTokenFingerprintShape(t *testing.T) {
	a := &agent{o: options{dataDir: t.TempDir()}, conf: &conf{}}
	_ = writeAtomic(a.tokenPath(), []byte("tok123"), 0o600)
	fp := a.tokenFingerprint()
	if strings.Count(fp, ":") != 3 || len(fp) != 11 {
		t.Fatalf("指纹形状不对: %q", fp)
	}
	for _, part := range strings.Split(fp, ":") {
		if len(part) != 2 {
			t.Fatalf("每段应为两位十六进制: %q", fp)
		}
	}
}

func TestProxiesJSON(t *testing.T) {
	p := proxyInfo{Name: "sip", Status: "online"}
	p.Conf.Type = "tcp"
	p.Conf.RemotePort = 16000
	s := proxiesJSON([]proxyInfo{p})
	if !strings.Contains(s, `"remote_port":16000`) || !strings.Contains(s, `"status":"running"`) {
		t.Fatalf("字段名/状态翻译不对: %s", s)
	}
	bad := proxyInfo{Name: "x", Status: "waiting"}
	if out := proxiesJSON([]proxyInfo{bad}); !strings.Contains(out, `"status":"error"`) || !strings.Contains(out, `"last_error":"waiting"`) {
		t.Fatalf("非 online 应翻成 error 并带上原词: %s", out)
	}
	if proxiesJSON(nil) != "[]" {
		t.Fatalf("空列表应该输出 []")
	}
}

func TestFirstVersionToken(t *testing.T) {
	cases := map[string]string{
		"0.69.1\n":              "0.69.1",
		"frps version 0.69.1\n": "0.69.1",
		"v0.69.1\n":             "0.69.1",
		"":                      "",
		"command not found\n":   "",
	}
	for in, want := range cases {
		if got := firstVersionToken(in); got != want {
			t.Fatalf("firstVersionToken(%q) = %q，期望 %q", in, got, want)
		}
	}
}

func TestBuildInfoParses(t *testing.T) {
	p := filepath.Join(t.TempDir(), "build.json")
	raw := `{"agent":"0.2.0","frps":"0.69.1","image":"repo.local.com/alpine-frp-server:1.0.0","image_version":"1.0.0","build_commit":"a1b2c3d","built_at":"2026-12-13T14:22:31+08:00"}`
	if err := os.WriteFile(p, []byte(raw), 0o644); err != nil {
		t.Fatal(err)
	}
	os.Setenv("FRPS_BUILD_INFO", p)
	biOnce, biCache = sync.Once{}, buildInfo{}
	bi := loadBuildInfo()
	if bi.Image != "repo.local.com/alpine-frp-server:1.0.0" || bi.Frp != "0.69.1" || bi.ImageVersion != "1.0.0" {
		t.Fatalf("解析结果不对: %+v", bi)
	}
	if bi.Agent != "0.2.0" || bi.BuildCommit != "a1b2c3d" || bi.BuiltAt == "" {
		t.Fatalf("agent/commit/time 不对: %+v", bi)
	}
}

// 缺文件或坏 JSON 一律留空字符串，不许退回 unknown
func TestBuildInfoMissingOrBrokenLeavesEmpty(t *testing.T) {
	os.Setenv("FRPS_BUILD_INFO", filepath.Join(t.TempDir(), "nope.json"))
	biOnce, biCache = sync.Once{}, buildInfo{}
	if bi := loadBuildInfo(); bi.Image != "" || bi.Frp != "" {
		t.Fatalf("缺文件应留空: %+v", bi)
	}
	p := filepath.Join(t.TempDir(), "build.json")
	if err := os.WriteFile(p, []byte("{oops"), 0o644); err != nil {
		t.Fatal(err)
	}
	os.Setenv("FRPS_BUILD_INFO", p)
	biOnce, biCache = sync.Once{}, buildInfo{}
	if bi := loadBuildInfo(); bi.Image != "" || bi.ImageVersion != "" {
		t.Fatalf("坏 JSON 应留空: %+v", bi)
	}
}
