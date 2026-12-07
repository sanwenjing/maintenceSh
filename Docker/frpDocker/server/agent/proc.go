package main

import (
	"log"
	"os"
	"os/exec"
	"sync"
	"syscall"
	"time"
)

// frpsProc 看住 frps 子进程。为什么不让 frps 直接当 PID 1：
// 0.69.1 不支持 SIGHUP 重载（实测发 HUP 直接退出），配置变更只能靠"重启进程"，
// 所以必须有人在容器里能把它拉起来。
type frpsProc struct {
	bin  string
	conf string

	mu       sync.Mutex
	cmd      *exec.Cmd
	done     chan struct{}
	gen      int
	stopping bool
	started  time.Time
	backoff  time.Duration
}

func (p *frpsProc) Start() error {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.startLocked()
}

func (p *frpsProc) startLocked() error {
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

func (p *frpsProc) waitLoop(gen int, cmd *exec.Cmd, done chan struct{}) {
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

	log.Printf("[x] frps 意外退出（%v），%s 后重启", err, delay)
	time.Sleep(delay)

	p.mu.Lock()
	defer p.mu.Unlock()
	if gen != p.gen || p.stopping {
		return
	}
	if err := p.startLocked(); err != nil {
		log.Printf("[x] frps 重启失败: %v", err)
	}
}

func (p *frpsProc) Stop() {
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

func (p *frpsProc) Restart() error {
	p.Stop()
	p.mu.Lock()
	defer p.mu.Unlock()
	p.backoff = 0
	return p.startLocked()
}

func (p *frpsProc) Uptime() int {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.cmd == nil {
		return 0
	}
	return int(time.Since(p.started).Seconds())
}
