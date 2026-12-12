// frps-agent：服务端容器里的"班长"。
//
//	1. 看住 frps 子进程（0.69.1 不支持 SIGHUP，配置变更只能重启进程）
//	2. 每 60 秒向 Host 后台报到：版本、端口池、隧道、是否在线
//	3. 收到 reload / restart 就改 /data/frps.toml 再拉起子进程；revoke 就清凭据停服
//
// 零第三方依赖：构建机不通 proxy.golang.org，只能用标准库。
package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"log"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"
)

var agentVersion = "dev"

type options struct {
	apiURL   string
	apiKey   string
	name     string
	dataDir  string
	binPath  string
	interval time.Duration
}

func loadOptions() options {
	o := options{
		apiURL:   strings.TrimSpace(os.Getenv("FRPS_API_URL")),
		apiKey:   strings.TrimSpace(os.Getenv("FRPS_API_KEY")),
		name:     strings.TrimSpace(os.Getenv("FRPS_NAME")),
		dataDir:  envOr("FRPS_DATA_DIR", "/data"),
		binPath:  envOr("FRPS_BIN", "/usr/local/bin/frps"),
		interval: 60 * time.Second,
	}
	if v := atoi(os.Getenv("FRPS_HEARTBEAT")); v >= 5 {
		o.interval = time.Duration(v) * time.Second
	}
	if o.name == "" {
		o.name = "frps"
	}
	return o
}

type agent struct {
	o    options
	api  *apiClient
	proc *frpsProc

	mu         sync.Mutex
	conf       *conf
	appliedRev int
	failedRev  int
	cooldown   time.Time
	revoked    bool
	quit       chan struct{}
}

func (a *agent) confPath() string  { return filepath.Join(a.o.dataDir, "frps.toml") }
func (a *agent) tokenPath() string { return filepath.Join(a.o.dataDir, "token") }
func (a *agent) statePath() string { return filepath.Join(a.o.dataDir, "agent-state.json") }

func main() {
	log.SetFlags(log.LstdFlags)
	log.SetPrefix("[agent] ")
	log.Printf("frps-agent %s 启动", agentVersion)

	a, err := newAgent()
	if err != nil {
		log.Fatalf("[x] %v", err)
	}
	if err := a.run(); err != nil {
		log.Fatalf("[x] %v", err)
	}
	log.Printf("[i] 已退出")
}

func newAgent() (*agent, error) {
	o := loadOptions()
	if err := os.MkdirAll(filepath.Join(o.dataDir, "logs"), 0o755); err != nil {
		return nil, err
	}
	a := &agent{o: o, quit: make(chan struct{})}

	c, err := loadConf(a.confPath())
	if err != nil {
		return nil, errf("读不到 %s: %v", a.confPath(), err)
	}
	a.conf = c
	a.appliedRev = loadRev(a.statePath())

	// 配置里内联了 auth.token 但没有 /data/token：补一份，统一成 tokenSource 文件形式
	if a.tokenString() == "" {
		return nil, errf("配置里既没有 auth.token，也没有 %s", a.tokenPath())
	}

	if o.apiURL == "" || o.apiKey == "" {
		log.Printf("[i] 未配置中心（FRPS_API_URL / FRPS_API_KEY 为空），只做服务端，不上报")
	} else {
		a.api = newAPIClient(o.apiURL, o.apiKey)
		log.Printf("[i] 上报目标 %s，服务端名 %s，间隔 %s", o.apiURL, o.name, o.interval)
	}

	a.proc = &frpsProc{bin: o.binPath, conf: a.confPath()}
	return a, nil
}

func (a *agent) run() error {
	bi := loadBuildInfo()
	log.Printf("[i] 自检 frps_version=%s frps_image=%s build_commit=%s built_at=%s",
		frpsVersion(a.o.binPath, bi.Frp), bi.Image, bi.BuildCommit, bi.BuiltAt)

	if err := a.proc.Start(); err != nil {
		return errf("frps 启动失败: %v", err)
	}
	a.startLogTail()

	sig := make(chan os.Signal, 2)
	signal.Notify(sig, syscall.SIGTERM, syscall.SIGINT)
	go func() {
		<-sig
		log.Printf("[i] 收到退出信号，停 frps")
		a.proc.Stop()
		close(a.quit)
	}()

	if a.api == nil {
		<-a.quit
		return nil
	}
	a.tick()
	t := time.NewTicker(a.o.interval)
	defer t.Stop()
	for {
		select {
		case <-t.C:
			a.tick()
		case <-a.quit:
			return nil
		}
	}
}

func (a *agent) tick() {
	if a.revoked || time.Now().Before(a.cooldown) {
		return
	}
	defer func() {
		if r := recover(); r != nil {
			log.Printf("[x] 心跳异常: %v", r)
		}
	}()

	d := a.dash()
	info, ierr := d.info()
	proxies, perr := d.proxies()
	bi := loadBuildInfo()
	if ierr != nil || perr != nil {
		// dashboard 读不到就退化成"只报活"：字段用配置文件里的值兜底
		info = serverInfo{Version: frpsVersion(a.o.binPath, bi.Frp), BindPort: a.conf.BindPort, AllowPortsStr: a.conf.AllowPorts}
		proxies = nil
	}
	if strings.TrimSpace(info.Version) == "" {
		info.Version = frpsVersion(a.o.binPath, bi.Frp)
	}

	resp, err := a.api.post(map[string]string{
		"action":        "frps_state",
		"name":          a.o.name,
		"token_fp":      a.tokenFingerprint(),
		"frps_version":  info.Version,
		"frps_image":    bi.Image,
		"image_version": bi.ImageVersion,
		"build_commit":  bi.BuildCommit,
		"built_at":      bi.BuiltAt,
		"bind_port":     itoa(info.BindPort),
		"allow_ports":   info.AllowPortsStr,
		"uptime":        itoa(a.proc.Uptime()),
		"proxies":       proxiesJSON(proxies),
		"applied_rev":   itoa(a.currentRev()),
	})
	if err != nil {
		log.Printf("[x] 上报失败: %v", err)
		return
	}
	if resp.Revoked == 1 {
		a.revoke()
		return
	}
	if resp.Success == 0 {
		log.Printf("[!] 后台拒绝上报：code=%d msg=%s", resp.Code, resp.Msg)
		if resp.Code == 401 || resp.Code == 403 {
			a.cooldown = time.Now().Add(5 * time.Minute)
		}
		return
	}

	acts := make(map[string]bool, len(resp.Actions))
	for _, x := range resp.Actions {
		acts[strings.TrimSpace(x)] = true
	}

	switch {
	case resp.Config != nil && resp.Rev > a.currentRev() && resp.Rev != a.failedRevNow():
		a.apply(resp.Rev, resp.Config)
	case acts["reload"] || acts["restart"]:
		log.Printf("[i] 后台要求 %s（无配置变更）", strings.Join(resp.Actions, ","))
		if err := a.proc.Restart(); err != nil {
			log.Printf("[x] 重启失败: %v", err)
		}
	}
}

func (a *agent) apply(rev int, cfg *reloadCfg) {
	log.Printf("[i] 应用 rev=%d：token=%v allow_ports=%q tls=%d", rev, cfg.Token != "", cfg.AllowPorts, cfg.TLS)

	c, err := loadConf(a.confPath()) // 重新读盘，别拿内存里的旧副本改
	if err != nil {
		a.fail(rev, "读配置失败: "+err.Error())
		return
	}

	if cfg.Token != "" {
		if err := writeAtomic(a.tokenPath(), []byte(cfg.Token), 0o600); err != nil {
			a.fail(rev, "写 token 失败: "+err.Error())
			return
		}
		c.setToken(cfg.Token)
	}
	if cfg.AllowPorts != "" {
		start, end, perr := parseRange(cfg.AllowPorts)
		if perr != nil {
			a.fail(rev, "allow_ports 格式不对: "+cfg.AllowPorts)
			return
		}
		c.setAllowPorts(start, end)
	}
	c.setTLSForce(cfg.TLS == 1)

	if err := c.save(); err != nil {
		a.fail(rev, "写配置失败: "+err.Error())
		return
	}
	a.mu.Lock()
	a.conf = c
	a.mu.Unlock()

	// 0.69.1 没有 SIGHUP，只能重启进程：秒级断流，frpc 侧会自动重连
	if err := a.proc.Restart(); err != nil {
		a.fail(rev, "重启失败: "+err.Error())
		return
	}
	if ok, msg := a.waitDash(15 * time.Second); !ok {
		a.fail(rev, msg)
		return
	}

	a.mu.Lock()
	a.appliedRev = rev
	a.failedRev = 0
	a.mu.Unlock()
	saveRev(a.statePath(), rev)
	log.Printf("[i] rev=%d 已生效（端口池 %s）", rev, c.AllowPorts)
}

func (a *agent) fail(rev int, msg string) {
	log.Printf("[x] rev=%d 失败：%s", rev, msg)
	a.mu.Lock()
	a.failedRev = rev // 同一版不自动重试，避免每 60 秒重启一次
	a.mu.Unlock()
}

func (a *agent) waitDash(timeout time.Duration) (bool, string) {
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		if _, err := a.dash().info(); err == nil {
			return true, ""
		}
		time.Sleep(500 * time.Millisecond)
	}
	return false, "重启后 dashboard 15 秒内没起来"
}

func (a *agent) revoke() {
	log.Printf("[!] 凭据已被吊销：停止 frps 并清除本地 token")
	a.revoked = true
	a.proc.Stop()
	_ = os.Remove(a.tokenPath())
}

func (a *agent) dash() dash {
	a.mu.Lock()
	c := a.conf
	a.mu.Unlock()
	port := c.DashPort
	if port == 0 {
		port = 7500
	}
	return dash{port: port, user: c.DashUser, pass: c.DashPass}
}

func (a *agent) tokenString() string {
	if raw, err := os.ReadFile(a.tokenPath()); err == nil && strings.TrimSpace(string(raw)) != "" {
		return strings.TrimSpace(string(raw))
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.conf.Token
}

// tokenFingerprint：sha256 前 8 字节，形如 3f:a1:9c:02:…（与后台页面显示的指纹同构）
func (a *agent) tokenFingerprint() string {
	tok := a.tokenString()
	if tok == "" {
		return ""
	}
	sum := sha256.Sum256([]byte(tok))
	b := sum[:4]
	parts := make([]string, len(b))
	for i, x := range b {
		parts[i] = hex.EncodeToString([]byte{x})
	}
	return strings.Join(parts, ":")
}

func (a *agent) currentRev() int {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.appliedRev
}

func (a *agent) failedRevNow() int {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.failedRev
}

// proxiesJSON：输出给后台的字段名按规格走（remote_port / status / last_error），
// 内部把 frps 的 online 翻译成 running —— 与 frpc 侧的语义对齐，后台只认这一套。
func proxiesJSON(ps []proxyInfo) string {
	arr := make([]map[string]interface{}, 0, len(ps))
	for _, p := range ps {
		st := "error"
		if p.Status == "online" {
			st = "running"
		}
		errText := ""
		if st == "error" {
			errText = p.Status
		}
		arr = append(arr, map[string]interface{}{
			"name":        p.Name,
			"type":        p.Conf.Type,
			"remote_port": p.Conf.RemotePort,
			"status":      st,
			"last_error":  errText,
		})
	}
	b, _ := json.Marshal(arr)
	return string(b)
}

func parseRange(s string) (int, int, error) {
	parts := strings.SplitN(strings.TrimSpace(s), "-", 2)
	if len(parts) != 2 {
		return 0, 0, errf("不是 a-b 形式")
	}
	start, err1 := atoiE(parts[0])
	end, err2 := atoiE(parts[1])
	if err1 != nil || err2 != nil || start <= 0 || end < start || end > 65535 {
		return 0, 0, errf("范围非法")
	}
	return start, end, nil
}

func atoiE(s string) (int, error) {
	s = strings.TrimSpace(s)
	n := 0
	if s == "" {
		return 0, errf("空")
	}
	for _, r := range s {
		if r < '0' || r > '9' {
			return 0, errf("非数字")
		}
		n = n*10 + int(r-'0')
	}
	return n, nil
}

// ---- 版本与状态文件 ----

// frpsVersion 每次调用都现读 frps -v（60 秒一次、一次 ~5ms，可以忽略），
// 失败退到 --version、再退到 build.json 的构建期值，最后留空字符串。
func frpsVersion(bin, fallback string) string {
	for _, flag := range []string{"-v", "--version"} {
		out, err := exec.Command(bin, flag).Output()
		if err != nil {
			continue
		}
		if v := firstVersionToken(string(out)); v != "" {
			return v
		}
	}
	return fallback
}

func firstVersionToken(s string) string {
	for _, f := range strings.Fields(s) {
		f = strings.TrimPrefix(f, "v")
		if f == "" || f[0] < '0' || f[0] > '9' {
			continue
		}
		return f
	}
	return ""
}

func loadRev(path string) int {
	var s struct {
		AppliedRev int `json:"applied_rev"`
	}
	if raw, err := os.ReadFile(path); err == nil {
		_ = json.Unmarshal(raw, &s)
	}
	return s.AppliedRev
}

func saveRev(path string, rev int) {
	raw, _ := json.MarshalIndent(map[string]int{"applied_rev": rev}, "", "  ")
	_ = writeAtomic(path, raw, 0o600)
}
