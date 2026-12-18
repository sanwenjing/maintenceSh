// frpc-agent：容器里的"班长"。
//
//	1. 看住 frpc 子进程（意外退出指数退避重启）
//	2. 每 60 秒向 Host 后台报到（action=frp_state），顺带取配置
//	3. 把下发的隧道原子落到 /data/frpc.toml，热加载或重启，然后回报结果
//	4. 中心要日志时，把最近 200 行捎回去（中心不存日志）
//
// 零第三方依赖：构建机不通 proxy.golang.org，只能用标准库。
package main

import (
	"encoding/json"
	"fmt"
	"log"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"syscall"
	"time"
)

var agentVersion = "dev"

type options struct {
	apiURL     string
	apiKey     string
	hostname   string
	serverID   int
	dataDir    string
	logLevel   string
	binPath    string
	interval   time.Duration
	webPort    int
}

func loadOptions() options {
	o := options{
		apiURL:   strings.TrimSpace(os.Getenv("FRP_API_URL")),
		apiKey:   strings.TrimSpace(os.Getenv("FRP_API_KEY")),
		hostname: strings.TrimSpace(os.Getenv("FRP_HOSTNAME")),
		dataDir:  envOr("FRP_DATA_DIR", "/data"),
		logLevel: envOr("FRP_LOG_LEVEL", "info"),
		binPath:  envOr("FRP_BIN", "/usr/local/bin/frpc"),
		webPort:  7400,
		interval: 60 * time.Second,
	}
	if o.hostname == "" {
		o.hostname, _ = os.Hostname()
	}
	o.serverID = atoi(os.Getenv("FRP_SERVER_ID"))
	if v := atoi(os.Getenv("FRP_WEB_PORT")); v > 0 {
		o.webPort = v
	}
	if v := atoi(os.Getenv("FRP_HEARTBEAT")); v >= 5 {
		o.interval = time.Duration(v) * time.Second
	}
	return o
}

type agent struct {
	o     options
	api   *apiClient
	proc  *frpcProc
	logs  *ringBuf
	state *agentState

	mu        sync.Mutex
	lastConf  []byte
	lastToken []byte
	cooldown  time.Time
	revoked   bool
	failedRev int      // 这一版应用失败过：等后台改版本再试，别 60 秒一次来回重启
	lastNames []string // 上一版生效的隧道名，用来识别"删隧道"
	quit      chan struct{}
}

func (a *agent) confPath() string  { return filepath.Join(a.o.dataDir, "frpc.toml") }
func (a *agent) tokenPath() string { return filepath.Join(a.o.dataDir, "token") }
func (a *agent) dotsDir() string   { return filepath.Join(a.o.dataDir, "dots") }

func main() {
	log.SetFlags(log.LstdFlags)
	log.SetPrefix("[agent] ")
	log.Printf("frpc-agent %s 启动", agentVersion)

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
	for _, d := range []string{o.dataDir, filepath.Join(o.dataDir, "logs"), filepath.Join(o.dataDir, "dots")} {
		if err := os.MkdirAll(d, 0o755); err != nil {
			return nil, err
		}
	}

	a := &agent{o: o, logs: newRing(200), quit: make(chan struct{})}
	a.state = loadState(filepath.Join(o.dataDir, "agent-state.json"))

	if err := a.bootstrapToken(); err != nil {
		return nil, err
	}
	if err := a.bootstrapConf(); err != nil {
		return nil, err
	}
	if raw, err := os.ReadFile(a.confPath()); err == nil {
		a.lastConf = raw
		a.lastNames = proxyNamesFromTOML(string(raw))
	}
	if raw, err := os.ReadFile(a.tokenPath()); err == nil {
		a.lastToken = raw
	}

	if o.apiURL == "" || o.apiKey == "" {
		log.Printf("[i] 未配置中心（FRP_API_URL / FRP_API_KEY 为空），只做纯转发，不上报")
	} else if hn, _ := os.Hostname(); o.hostname != hn {
		// 绑定不一致时报上去必然 403，与其沉默失败，不如先在本地喊出来
		log.Printf("[!] FRP_HOSTNAME=%s 与容器 hostname=%s 不一致，本次不上报（检查签发包）", o.hostname, hn)
	} else {
		a.api = newAPIClient(o.apiURL, o.apiKey)
		log.Printf("[i] 上报目标 %s，身份 %s，间隔 %s", o.apiURL, o.hostname, o.interval)
	}

	a.proc = &frpcProc{bin: o.binPath, conf: a.confPath(), webPort: o.webPort}
	return a, nil}

func (a *agent) bootstrapToken() error {
	if raw, err := os.ReadFile(a.tokenPath()); err == nil && len(strings.TrimSpace(string(raw))) > 0 {
		return nil
	}
	if tok := strings.TrimSpace(os.Getenv("FRP_TOKEN")); tok != "" {
		if err := writeAtomic(a.tokenPath(), []byte(tok), 0o600); err != nil {
			return err
		}
		log.Printf("[i] 已把 FRP_TOKEN 写入 %s", a.tokenPath())
		return nil
	}
	return errf("没有 token：给环境变量 FRP_TOKEN，或在 %s 里放一份", a.tokenPath())
}

func (a *agent) bootstrapConf() error {
	if _, err := os.Stat(a.confPath()); err == nil {
		return nil
	}
	addr := strings.TrimSpace(os.Getenv("FRP_SERVER_ADDR"))
	if addr == "" {
		return errf("首次启动必须给 FRP_SERVER_ADDR，或在 %s 里放好配置", a.confPath())
	}
	tok, _ := os.ReadFile(a.tokenPath())
	d := desired{Server: serverCfg{Addr: addr, Port: atoi(envOr("FRP_SERVER_PORT", "7000")), Token: string(tok), TLS: 1}}
	if err := writeAtomic(a.confPath(), []byte(renderTOML(d, a.o)), 0o644); err != nil {
		return err
	}
	log.Printf("[i] 首次启动，已生成 %s（服务端 %s）", a.confPath(), addr)
	return nil
}

func (a *agent) run() error {
	bi := loadBuildInfo()
	log.Printf("[i] 自检 frpc_version=%s frpc_image=%s build_commit=%s built_at=%s",
		frpcVersion(a.o.binPath, bi.Frp), bi.Image, bi.BuildCommit, bi.BuiltAt)

	if err := a.proc.Start(); err != nil {
		return errf("frpc 启动失败: %v", err)
	}
	a.startLogTail()

	sig := make(chan os.Signal, 2)
	signal.Notify(sig, syscall.SIGTERM, syscall.SIGINT)
	go func() {
		<-sig
		log.Printf("[i] 收到退出信号，停 frpc")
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
	if a.revoked {
		return
	}
	if time.Now().Before(a.cooldown) {
		return
	}
	defer func() {
		if r := recover(); r != nil {
			log.Printf("[x] 心跳异常: %v", r)
		}
	}()

	bi := loadBuildInfo()
	resp, err := a.api.state(map[string]string{
		"hostname":      a.o.hostname,
		"client_type":   "frp",
		"agent_version": agentVersion,
		// frpc_version 每次心跳现读 frpc -v，不在 agent 里写死；
		// 读不到就退到 build.json 里构建期记录的值，再读不到就留空字符串。
		"frpc_version":  frpcVersion(a.o.binPath, bi.Frp),
		"frpc_image":    bi.Image,
		"image_version": bi.ImageVersion,
		"build_commit":  bi.BuildCommit,
		"built_at":      bi.BuiltAt,
		"arch":          bi.Arch,
		"applied_rev":   itoa(a.currentRev()),
		"server_id":     itoa(a.o.serverID),
		"tunnels":       tunnelsJSON(a.proc.Tunnels()),
		"uptime":        itoa(a.proc.Uptime()),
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
		a.apply(resp.Rev, resp.Config, acts)
	case acts["restart"]:
		log.Printf("[i] 后台要求重启 frpc")
		if err := a.proc.Restart(); err != nil {
			a.report(resp.Rev, "error", "重启失败: "+err.Error())
			return
		}
		a.report(resp.Rev, "applied", "")
	case acts["rollback"]:
		a.rollback(resp.Rev, "后台要求回滚")
	}

	if resp.LogRequest != nil && resp.LogRequest.Token != "" {
		a.uploadLogs(*resp.LogRequest)
	}
}

func (a *agent) currentRev() int {
	rev, _ := a.state.snapshot()
	return rev
}

func (a *agent) failedRevNow() int {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.failedRev
}

func (a *agent) apply(rev int, d *desired, acts map[string]bool) {
	if err := validate(d); err != nil {
		log.Printf("[x] rev=%d 配置非法: %v", rev, err)
		a.report(rev, "error", "配置非法: "+err.Error())
		return
	}

	oldConf, _ := os.ReadFile(a.confPath())
	oldToken, _ := os.ReadFile(a.tokenPath())

	toml := renderTOML(*d, a.o)
	_ = os.WriteFile(filepath.Join(a.dotsDir(), fmt.Sprintf("%d.toml", rev)), []byte(toml), 0o644)

	if err := writeAtomic(a.tokenPath(), []byte(d.Server.Token), 0o600); err != nil {
		a.failApply(rev, oldConf, oldToken, "写 token 失败: "+err.Error())
		return
	}
	if err := writeAtomic(a.confPath(), []byte(toml), 0o644); err != nil {
		a.failApply(rev, oldConf, oldToken, "写配置失败: "+err.Error())
		return
	}

	_, prev := a.state.snapshot()
	connChanged := prev.Addr != "" && (prev.Addr != d.Server.Addr ||
		prev.Port != d.Server.Port ||
		prev.TLS != d.Server.TLS ||
		prev.Token != tokenHash(d.Server.Token))

	// 删隧道也走重启：热加载加/改稳妥，删掉一条在个别版本上有残留的余地
	a.mu.Lock()
	removed := removedAny(a.lastNames, proxyNames(d.Proxies))
	a.mu.Unlock()

	var err error
	if acts["restart"] || connChanged || removed {
		log.Printf("[i] rev=%d：连接参数有变 / 有隧道被删，重启 frpc", rev)
		err = a.proc.Restart()
	} else {
		log.Printf("[i] rev=%d：热加载（%d 条隧道）", rev, len(d.Proxies))
		err = a.proc.Reload()
		if err != nil {
			log.Printf("[!] 热加载失败（%v），退化为重启", err)
			err = a.proc.Restart()
		}
	}
	if err != nil {
		a.failApply(rev, oldConf, oldToken, "应用失败: "+err.Error())
		return
	}

	if ok, msg := a.proc.WaitAll(proxyNames(d.Proxies), 15*time.Second); !ok {
		a.failApply(rev, oldConf, oldToken, msg)
		return
	}

	a.mu.Lock()
	if oldConf != nil {
		a.lastConf = oldConf
	}
	if oldToken != nil {
		a.lastToken = oldToken
	}
	a.failedRev = 0
	a.lastNames = proxyNames(d.Proxies)
	a.mu.Unlock()

	if err := a.state.save(rev, d.Server); err != nil {
		log.Printf("[!] 状态保存失败: %v", err)
	}
	log.Printf("[i] rev=%d 已生效，隧道 %s", rev, strings.Join(proxyNames(d.Proxies), ","))
	a.report(rev, "applied", "")
}

func (a *agent) rollback(rev int, why string) {
	log.Printf("[!] 回滚：%s", why)
	a.mu.Lock()
	a.failedRev = rev
	conf, tok := a.lastConf, a.lastToken
	a.mu.Unlock()
	if len(conf) == 0 {
		a.report(rev, "error", "没有可回滚的配置")
		return
	}
	_ = writeAtomic(a.confPath(), conf, 0o644)
	if len(tok) > 0 {
		_ = writeAtomic(a.tokenPath(), tok, 0o600)
	}
	if err := a.proc.Restart(); err != nil {
		a.report(rev, "error", "回滚后重启失败: "+err.Error())
		return
	}
	a.report(rev, "rolled_back", why)
}

// failApply：把磁盘上的配置恢复成上一份，重启，然后如实回报
func (a *agent) failApply(rev int, oldConf, oldToken []byte, msg string) {
	log.Printf("[x] rev=%d 应用失败：%s", rev, msg)
	a.mu.Lock()
	a.failedRev = rev // 同一版不再自动重试，避免每 60 秒重启一次抖动
	a.mu.Unlock()
	if len(oldConf) > 0 {
		_ = writeAtomic(a.confPath(), oldConf, 0o644)
		if len(oldToken) > 0 {
			_ = writeAtomic(a.tokenPath(), oldToken, 0o600)
		}
		_ = a.proc.Restart()
	}
	a.report(rev, "rolled_back", msg)
}

func (a *agent) report(rev int, result, errMsg string) {
	if a.api == nil {
		return
	}
	if len(errMsg) > 200 {
		errMsg = errMsg[:200]
	}
	resp, err := a.api.result(map[string]string{
		"hostname": a.o.hostname,
		"rev":      itoa(rev),
		"result":   result,
		"error":    errMsg,
		"tunnels":  tunnelsJSON(a.proc.Tunnels()),
	})
	if err != nil {
		log.Printf("[x] 回报失败: %v", err)
		return
	}
	if resp.Success == 0 {
		log.Printf("[!] 回报被拒: code=%d msg=%s", resp.Code, resp.Msg)
	}
}

func (a *agent) uploadLogs(req logReq) {
	cursor := int64(atoi(req.Cursor))
	lines, next := a.logs.since(cursor, req.Limit)
	if len(lines) == 0 {
		log.Printf("[i] 中心要日志，但没有新行（cursor=%d）", cursor)
		return
	}
	if _, err := a.api.logs(req.Token, req.Cursor, lines, next); err != nil {
		log.Printf("[x] 日志上传失败: %v", err)
		return
	}
	log.Printf("[i] 已上传 %d 行日志（cursor %d→%d）", len(lines), cursor, next)
}

func (a *agent) revoke() {
	log.Printf("[!] 凭据已被吊销：停止隧道并清除本地 token")
	a.revoked = true
	a.proc.Stop()
	_ = os.Remove(a.tokenPath())
}

func tunnelsJSON(tn []tunnelStat) string {
	arr := make([]map[string]string, 0, len(tn))
	for _, t := range tn {
		arr = append(arr, map[string]string{"name": t.Name, "status": t.Status})
	}
	b, _ := json.Marshal(arr)
	return string(b)
}

func proxyNames(ps []proxyCfg) []string {
	out := make([]string, 0, len(ps))
	for _, p := range ps {
		out = append(out, p.Name)
	}
	return out
}

// removedAny：新的一版是否少了某条隧道
func removedAny(old, cur []string) bool {
	if len(old) == 0 {
		return false
	}
	keep := make(map[string]bool, len(cur))
	for _, n := range cur {
		keep[n] = true
	}
	for _, n := range old {
		if !keep[n] {
			return true
		}
	}
	return false
}

var nameLineRe = regexp.MustCompile(`(?m)^name = "([A-Za-z0-9_.-]{1,64})"`)

func proxyNamesFromTOML(s string) []string {
	var out []string
	for _, m := range nameLineRe.FindAllStringSubmatch(s, -1) {
		out = append(out, m[1])
	}
	return out
}

// frpcVersion 每次调用都真去执行 frpc -v，不用缓存：
// 一次进程启动 ~5ms，60 秒一次可以忽略；换来的是"镜像里换了二进制也能立刻看到"。
// 失败时依次退到 -v 之外的 --version、build.json 里的构建期值，最后留空字符串 ——
// 绝不返回 "unknown"，也不让版本字段影响心跳。
func frpcVersion(bin, fallback string) string {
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

// firstVersionToken 从 "0.69.1" / "frpc version 0.69.1" / "v0.69.1" 里取出纯版本号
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

