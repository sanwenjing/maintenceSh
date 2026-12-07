package main

import (
	"encoding/json"
	"io"
	"log"
	"net/http"
	"os"
	"os/exec"
	"strings"
	"sync"
	"syscall"
	"time"
)

type tunnelStat struct {
	Name   string
	Status string // active | error
}

// frpcProc 看住 frpc 子进程：意外退出按指数退避重启，Stop/Restart 可控
type frpcProc struct {
	bin     string
	conf    string
	webPort int

	mu       sync.Mutex
	cmd      *exec.Cmd
	done     chan struct{}
	gen      int
	stopping bool
	started  time.Time
	backoff  time.Duration
}

func (p *frpcProc) Start() error {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.startLocked()
}

func (p *frpcProc) startLocked() error {
	cmd := exec.Command(p.bin, "-c", p.conf)
	cmd.Stdout = os.Stdout
	cmd.Stderr = os.Stderr
	if err := cmd.Start(); err != nil {
		return err
	}
	p.cmd = cmd
	p.done = make(chan struct{})
	p.gen++
	p.stopping = false
	p.started = time.Now()
	go p.waitLoop(p.gen, cmd, p.done)
	return nil
}

func (p *frpcProc) waitLoop(gen int, cmd *exec.Cmd, done chan struct{}) {
	err := cmd.Wait()
	close(done)

	p.mu.Lock()
	if gen != p.gen || p.stopping {
		p.mu.Unlock()
		return
	}
	p.cmd = nil
	if p.backoff < 3*time.Second {
		p.backoff = 3 * time.Second
	} else {
		p.backoff *= 2
	}
	if p.backoff > 60*time.Second {
		p.backoff = 60 * time.Second
	}
	delay := p.backoff
	p.mu.Unlock()

	log.Printf("[x] frpc 意外退出（%v），%s 后重启", err, delay)
	time.Sleep(delay)

	p.mu.Lock()
	defer p.mu.Unlock()
	if gen != p.gen || p.stopping {
		return
	}
	if err := p.startLocked(); err != nil {
		log.Printf("[x] frpc 重启失败: %v", err)
	}
}

func (p *frpcProc) Stop() {
	p.mu.Lock()
	cmd, done := p.cmd, p.done
	p.stopping = true
	p.gen++
	p.cmd = nil
	p.mu.Unlock()

	if cmd == nil || cmd.Process == nil {
		return
	}
	_ = cmd.Process.Signal(syscall.SIGTERM)
	if done == nil {
		return
	}
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		_ = cmd.Process.Kill()
		<-done
	}
}

func (p *frpcProc) Restart() error {
	p.Stop()
	p.mu.Lock()
	defer p.mu.Unlock()
	p.backoff = 0
	return p.startLocked()
}

func (p *frpcProc) Uptime() int {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.cmd == nil {
		return 0
	}
	return int(time.Since(p.started).Seconds())
}

func (p *frpcProc) adminGet(path string) (*http.Response, error) {
	hc := &http.Client{Timeout: 5 * time.Second}
	return hc.Get("http://127.0.0.1:" + itoa(p.webPort) + path)
}

// Reload：0.69 的 /api/reload 只认 GET，POST 一律 405（实测）
func (p *frpcProc) Reload() error {
	resp, err := p.adminGet("/api/reload")
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 256))
		return errf("reload 返回 %d: %s", resp.StatusCode, strings.TrimSpace(string(body)))
	}
	return nil
}

type statusEntry struct {
	Name   string `json:"name"`
	Type   string `json:"type"`
	Status string `json:"status"`
	Err    string `json:"err"`
}

func (p *frpcProc) Tunnels() []tunnelStat {
	resp, err := p.adminGet("/api/status")
	if err != nil {
		return nil
	}
	defer resp.Body.Close()

	var raw map[string][]statusEntry
	if err := json.NewDecoder(io.LimitReader(resp.Body, 1<<20)).Decode(&raw); err != nil {
		return nil
	}
	var out []tunnelStat
	for _, arr := range raw {
		for _, e := range arr {
			st := "error"
			if e.Status == "running" { // 注意：不是 online
				st = "active"
			}
			out = append(out, tunnelStat{Name: e.Name, Status: st})
		}
	}
	return out
}

// WaitAll 等到所有期望的隧道都 running，最长 timeout
func (p *frpcProc) WaitAll(names []string, timeout time.Duration) (bool, string) {
	if len(names) == 0 {
		return true, ""
	}
	deadline := time.Now().Add(timeout)
	var last string
	for time.Now().Before(deadline) {
		got := p.Tunnels()
		alive := make(map[string]bool, len(got))
		var missing, bad []string
		for _, t := range got {
			if t.Status == "active" {
				alive[t.Name] = true
			}
		}
		for _, n := range names {
			if !alive[n] {
				missing = append(missing, n)
			}
		}
		if len(missing) == 0 {
			return true, ""
		}
		bad = missing
		last = "未就绪: " + strings.Join(bad, ",")
		time.Sleep(time.Second)
	}
	return false, last
}
