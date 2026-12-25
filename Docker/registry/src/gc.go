package main

import (
	"context"
	"fmt"
	"io"
	"io/fs"
	"log"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"syscall"
	"time"
)

// ---------- registry 子进程监管 ----------

type RegistryProc struct {
	bin     string
	mu      sync.Mutex
	desired string
	cmd     *exec.Cmd
	wake    chan struct{}
}

func newRegistryProc(bin, initialConfig string) *RegistryProc {
	p := &RegistryProc{bin: bin, desired: initialConfig, wake: make(chan struct{}, 1)}
	go p.loop()
	return p
}

func (p *RegistryProc) loop() {
	for {
		p.mu.Lock()
		cfg := p.desired
		p.mu.Unlock()
		if cfg == "" {
			<-p.wake
			continue
		}
		cmd := exec.Command(p.bin, "serve", cfg)
		cmd.Stdout = os.Stdout
		cmd.Stderr = os.Stderr
		if err := cmd.Start(); err != nil {
			log.Printf("[registry] start failed: %v", err)
			time.Sleep(time.Second)
			continue
		}
		p.mu.Lock()
		p.cmd = cmd
		p.mu.Unlock()
		log.Printf("[registry] started pid=%d config=%s", cmd.Process.Pid, cfg)
		waitErr := cmd.Wait()
		p.mu.Lock()
		cur := p.cmd == cmd
		if cur {
			p.cmd = nil
		}
		newDesired := p.desired
		p.mu.Unlock()
		if newDesired == cfg && cur {
			log.Printf("[registry] exited unexpectedly: %v; restarting in 700ms", waitErr)
			time.Sleep(700 * time.Millisecond)
		} else {
			log.Printf("[registry] stopped: %v", waitErr)
		}
	}
}

func (p *RegistryProc) currentCmd() *exec.Cmd {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.cmd
}

func (p *RegistryProc) switchTo(cfg string) *exec.Cmd {
	old := p.currentCmd()
	p.mu.Lock()
	p.desired = cfg
	p.mu.Unlock()
	if old != nil && old.Process != nil {
		_ = old.Process.Signal(syscall.SIGTERM)
	}
	select {
	case p.wake <- struct{}{}:
	default:
	}
	return old
}

func (p *RegistryProc) waitSwitch(old *exec.Cmd, timeout time.Duration) error {
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		p.mu.Lock()
		cur := p.cmd
		desired := p.desired
		p.mu.Unlock()
		if desired != "" && cur != nil && cur != old {
			return nil
		}
		time.Sleep(80 * time.Millisecond)
	}
	return fmt.Errorf("registry 切换超时")
}

func (p *RegistryProc) stopAndWait(timeout time.Duration) {
	old := p.switchTo("")
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		p.mu.Lock()
		cur := p.cmd
		p.mu.Unlock()
		if cur == nil {
			return
		}
		time.Sleep(80 * time.Millisecond)
	}
	if old != nil && old.Process != nil {
		_ = old.Process.Kill()
	}
}

func (a *App) registryAlive() bool {
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, a.cfg.RegistryURL+"/v2/", nil)
	if err != nil {
		return false
	}
	if a.signer != nil {
		req.Header.Set("Authorization", "Bearer "+a.signer.Mint("registry-admin", []Access{{Type: "registry", Name: "catalog", Actions: []string{"*"}}}, 60*time.Second))
	}
	resp, err := a.client.Do(req)
	if err != nil {
		return false
	}
	_, _ = io.Copy(io.Discard, resp.Body)
	resp.Body.Close()
	return resp.StatusCode == http.StatusOK
}

func waitRegistryReady(a *App, timeout time.Duration) error {
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		if a.registryAlive() {
			return nil
		}
		time.Sleep(120 * time.Millisecond)
	}
	return fmt.Errorf("registry 在 %s 内未就绪", timeout)
}

// ---------- registry 配置生成 ----------

func (a *App) writeRegistryConfigs() error {
	certPath := filepath.Join(a.cfg.AdminDataDir, "signing.crt")
	base := fmt.Sprintf(`version: 0.1
log:
  level: info
  fields:
    service: registry
storage:
  cache:
    blobdescriptor: inmemory
  delete:
    enabled: true
  filesystem:
    rootdirectory: %s
http:
  addr: :5000
auth:
  token:
    realm: %s/auth/token
    service: %s
    issuer: %s
    rootcertbundle: %s
`, a.cfg.StorageDir, a.cfg.PublicBaseURL, a.cfg.TokenService, a.cfg.TokenIssuer, certPath)

	ro := strings.Replace(base, "  filesystem:\n", "  maintenance:\n    readonly:\n      enabled: true\n  filesystem:\n", 1)
	if err := os.MkdirAll(a.cfg.DistDir, 0o755); err != nil {
		return err
	}
	if err := os.WriteFile(a.cfg.ConfigRW, []byte(base), 0o644); err != nil {
		return err
	}
	if err := os.WriteFile(a.cfg.ConfigRO, []byte(ro), 0o644); err != nil {
		return err
	}
	return nil
}

// ---------- 垃圾回收 ----------

type GCStatus struct {
	State          string `json:"state"` // idle | running | done | error
	Phase          string `json:"phase,omitempty"`
	DeleteUntagged bool   `json:"delete_untagged"`
	StartedAt      string `json:"started_at,omitempty"`
	FinishedAt     string `json:"finished_at,omitempty"`
	DurationMs     int64  `json:"duration_ms,omitempty"`
	BeforeBytes    int64  `json:"before_bytes,omitempty"`
	AfterBytes     int64  `json:"after_bytes,omitempty"`
	FreedBytes     int64  `json:"freed_bytes,omitempty"`
	Summary        string `json:"summary,omitempty"`
	OutputTail     string `json:"output_tail,omitempty"`
	Error          string `json:"error,omitempty"`
	Runs           int    `json:"runs"`
}

type GCManager struct {
	a *App
	mu sync.Mutex
	st GCStatus

	storageMu    sync.Mutex
	storageAt    time.Time
	storageValue int64
}

func newGCManager(a *App) *GCManager {
	return &GCManager{a: a, st: GCStatus{State: "idle"}}
}

func (g *GCManager) Status() GCStatus {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.st
}

func (g *GCManager) Running() bool {
	g.mu.Lock()
	defer g.mu.Unlock()
	return g.st.State == "running"
}

func (g *GCManager) Start(deleteUntagged bool) bool {
	g.mu.Lock()
	if g.st.State == "running" {
		g.mu.Unlock()
		return false
	}
	g.st = GCStatus{State: "running", Phase: "starting", DeleteUntagged: deleteUntagged, StartedAt: time.Now().Format(time.RFC3339), Runs: g.st.Runs + 1}
	g.mu.Unlock()
	go g.run(deleteUntagged)
	return true
}

func (g *GCManager) setPhase(p string) {
	g.mu.Lock()
	g.st.Phase = p
	g.mu.Unlock()
}

var gcSummaryRe = regexp.MustCompile(`\d+ blobs marked[^\n]*`)

func (g *GCManager) run(deleteUntagged bool) {
	g.a.opMu.Lock()
	defer g.a.opMu.Unlock()
	start := time.Now()
	var (
		before, after  int64
		out            []byte
		runErr, restErr error
	)
	g.setPhase("measuring")
	before = dirSize(g.a.cfg.StorageDir)

	g.setPhase("switch_readonly")
	old := g.a.reg.switchTo(g.a.cfg.ConfigRO)
	err := g.a.reg.waitSwitch(old, 20*time.Second)
	if err == nil {
		err = waitRegistryReady(g.a, 20*time.Second)
	}
	if err == nil {
		g.setPhase("garbage_collect")
		args := []string{"garbage-collect"}
		if deleteUntagged {
			args = append(args, "--delete-untagged")
		}
		args = append(args, g.a.cfg.ConfigRO)
		out, runErr = exec.Command(g.a.cfg.RegistryBin, args...).CombinedOutput()
	} else {
		runErr = fmt.Errorf("切只读失败: %v", err)
	}

	g.setPhase("restore_rw")
	old2 := g.a.reg.switchTo(g.a.cfg.ConfigRW)
	if e := g.a.reg.waitSwitch(old2, 20*time.Second); e != nil {
		restErr = e
	} else if e := waitRegistryReady(g.a, 20*time.Second); e != nil {
		restErr = e
	}
	after = dirSize(g.a.cfg.StorageDir)
	g.storageInvalidate()

	tail := string(out)
	if len(tail) > 4000 {
		tail = tail[len(tail)-4000:]
	}
	summary := gcSummaryRe.FindString(string(out))

	g.mu.Lock()
	defer g.mu.Unlock()
	g.st.Phase = ""
	g.st.FinishedAt = time.Now().Format(time.RFC3339)
	g.st.DurationMs = time.Since(start).Milliseconds()
	g.st.BeforeBytes = before
	g.st.AfterBytes = after
	if before > after {
		g.st.FreedBytes = before - after
	} else {
		g.st.FreedBytes = 0
	}
	g.st.Summary = summary
	g.st.OutputTail = tail
	switch {
	case runErr != nil:
		g.st.State = "error"
		g.st.Error = fmt.Sprintf("garbage-collect 失败: %v", runErr)
	case restErr != nil:
		g.st.State = "error"
		g.st.Error = fmt.Sprintf("registry 恢复可写失败: %v", restErr)
	default:
		g.st.State = "done"
		g.st.Error = ""
	}
	log.Printf("[gc] state=%s before=%d after=%d freed=%d duration=%s%v", g.st.State, before, after, before-after, time.Since(start), func() string {
		if g.st.Error != "" {
			return " err=" + g.st.Error
		}
		return ""
	}())
}

func (g *GCManager) StorageBytes() int64 {
	g.storageMu.Lock()
	if !g.storageAt.IsZero() && time.Since(g.storageAt) < 30*time.Second {
		v := g.storageValue
		g.storageMu.Unlock()
		return v
	}
	g.storageMu.Unlock()
	v := dirSize(g.a.cfg.StorageDir)
	g.storageMu.Lock()
	g.storageValue = v
	g.storageAt = time.Now()
	g.storageMu.Unlock()
	return v
}

func (g *GCManager) storageInvalidate() {
	g.storageMu.Lock()
	g.storageAt = time.Time{}
	g.storageMu.Unlock()
}

func dirSize(root string) int64 {
	var total int64
	_ = filepath.WalkDir(root, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			return nil
		}
		if !d.IsDir() {
			if fi, e := d.Info(); e == nil {
				total += fi.Size()
			}
		}
		return nil
	})
	return total
}

func diskStats(path string) (free, total uint64) {
	var st syscall.Statfs_t
	if err := syscall.Statfs(path, &st); err != nil {
		return 0, 0
	}
	bs := uint64(st.Bsize)
	return uint64(st.Bavail) * bs, uint64(st.Blocks) * bs
}