package main

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"text/template"
	"time"
)

type hsConfigTemplateData struct {
	ServerURL         string
	DataDir           string
	BaseDomain        string
	TrustedProxies    []string
	ListenAddr        string
	MetricsListenAddr string
	GRPCListenAddr    string
	STUNListenAddr    string
	DerpRegionID      int
	DerpRegionCode    string
	DerpRegionName    string
	PublicIPv4        string
	PublicIPv6        string
}

// renderHeadscaleConfig renders the shipped template into the data directory.
// Keeping deployment-specific values in environment variables means the image
// and repository never contain a production domain or public address.
func renderHeadscaleConfig(cfg Config) error {
	raw, err := os.ReadFile(cfg.TemplatePath)
	if err != nil {
		return fmt.Errorf("read template %s: %w", cfg.TemplatePath, err)
	}
	tmpl, err := template.New("headscale-config").Parse(string(raw))
	if err != nil {
		return fmt.Errorf("parse template: %w", err)
	}
	data := hsConfigTemplateData{
		ServerURL:         cfg.ServerURL,
		DataDir:           cfg.DataDir,
		BaseDomain:        cfg.BaseDomain,
		TrustedProxies:    cfg.TrustedProxyList,
		ListenAddr:        cfg.HeadscaleAddr,
		MetricsListenAddr: cfg.MetricsListenAddr,
		GRPCListenAddr:    cfg.GRPCListenAddr,
		STUNListenAddr:    cfg.STUNListenAddr,
		DerpRegionID:      cfg.DerpRegionID,
		DerpRegionCode:    cfg.DerpRegionCode,
		DerpRegionName:    cfg.DerpRegionName,
		PublicIPv4:        cfg.PublicIPv4,
		PublicIPv6:        cfg.PublicIPv6,
	}
	var buf bytes.Buffer
	if err := tmpl.Execute(&buf, data); err != nil {
		return fmt.Errorf("execute template: %w", err)
	}
	target := cfg.HeadscaleConfigPath()
	tmp, err := os.CreateTemp(filepath.Dir(target), ".headscale-config-*.tmp")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	cleanup := func() {
		_ = os.Remove(tmpName)
	}
	if err := tmp.Chmod(0600); err != nil {
		_ = tmp.Close()
		cleanup()
		return err
	}
	if _, err := tmp.Write(buf.Bytes()); err != nil {
		_ = tmp.Close()
		cleanup()
		return err
	}
	if err := tmp.Sync(); err != nil {
		_ = tmp.Close()
		cleanup()
		return err
	}
	if err := tmp.Close(); err != nil {
		cleanup()
		return err
	}
	if err := os.Rename(tmpName, target); err != nil {
		cleanup()
		return err
	}
	return nil
}

// Supervisor owns the headscale child process. The panel is PID 1, forwards
// SIGTERM to the child, and restarts it if it exits unexpectedly.
type Supervisor struct {
	cfg     Config
	mu      sync.Mutex
	cmd     *exec.Cmd
	stopping bool
	stopCh  chan struct{}
	done    chan struct{}
}

func newSupervisor(cfg Config) *Supervisor {
	return &Supervisor{cfg: cfg, stopCh: make(chan struct{}), done: make(chan struct{})}
}

func (s *Supervisor) Start() {
	go func() {
		defer close(s.done)
		for {
			s.mu.Lock()
			if s.stopping {
				s.mu.Unlock()
				return
			}
			cmd := exec.Command(s.cfg.HeadscaleBin, "serve", "-c", s.cfg.HeadscaleConfigPath())
			cmd.Stdout = os.Stdout
			cmd.Stderr = os.Stderr
			cmd.Env = os.Environ()
			if err := cmd.Start(); err != nil {
				s.mu.Unlock()
				log.Printf("headscale failed to start: %v", err)
				select {
				case <-time.After(2 * time.Second):
				case <-s.stopCh:
					return
				}
				continue
			}
			s.cmd = cmd
			s.mu.Unlock()
			log.Printf("headscale started (pid=%d)", cmd.Process.Pid)

			err := cmd.Wait()

			s.mu.Lock()
			s.cmd = nil
			stopping := s.stopping
			s.mu.Unlock()
			if stopping {
				log.Printf("headscale stopped")
				return
			}
			log.Printf("headscale exited unexpectedly (%v); restarting in 1s", err)
			select {
			case <-time.After(time.Second):
			case <-s.stopCh:
				return
			}
		}
	}()
}

func (s *Supervisor) WaitReady(timeout time.Duration) bool {
	client := &http.Client{Timeout: 800 * time.Millisecond}
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		select {
		case <-s.stopCh:
			return false
		default:
		}
		resp, err := client.Get(s.cfg.HealthURL)
		if err == nil {
			body, _ := io.ReadAll(io.LimitReader(resp.Body, 256))
			resp.Body.Close()
			if resp.StatusCode == http.StatusOK && strings.Contains(string(body), "pass") {
				return true
			}
		}
		time.Sleep(250 * time.Millisecond)
	}
	return false
}

func (s *Supervisor) Stop() {
	s.mu.Lock()
	if !s.stopping {
		s.stopping = true
		close(s.stopCh)
	}
	cmd := s.cmd
	s.mu.Unlock()

	if cmd != nil && cmd.Process != nil {
		_ = cmd.Process.Signal(syscall.SIGTERM)
	}
	select {
	case <-s.done:
		return
	case <-time.After(5 * time.Second):
	}
	s.mu.Lock()
	cmd = s.cmd
	s.mu.Unlock()
	if cmd != nil && cmd.Process != nil {
		_ = cmd.Process.Kill()
	}
	select {
	case <-s.done:
	case <-time.After(2 * time.Second):
		log.Printf("warn: supervisor did not stop within deadline")
	}
}

// runRecoveryCLI implements `headnode-admin recovery` inside a running container.
func runRecoveryCLI() int {
	cfg := loadConfig()
	sock := cfg.ControlSocketPath()
	conn, err := net.DialTimeout("unix", sock, 3*time.Second)
	if err != nil {
		fmt.Fprintf(os.Stderr, "cannot reach running headnode panel at %s: %v\n", sock, err)
		fmt.Fprintln(os.Stderr, "make sure the headnode container is running, then retry.")
		return 1
	}
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(5 * time.Second))
	if _, err := conn.Write([]byte("recovery\n")); err != nil {
		fmt.Fprintf(os.Stderr, "send recovery request: %v\n", err)
		return 1
	}
	reply, err := io.ReadAll(io.LimitReader(conn, 16*1024))
	if err != nil {
		fmt.Fprintf(os.Stderr, "read recovery response: %v\n", err)
		return 1
	}
	text := string(reply)
	if strings.TrimSpace(text) == "" {
		fmt.Fprintln(os.Stderr, "empty recovery response")
		return 1
	}
	fmt.Print(text)
	if !strings.HasSuffix(text, "\n") {
		fmt.Println()
	}
	return 0
}

// serveControlSocket exposes a root-only Unix socket inside the container so
// `docker exec headnode headnode-admin recovery` can ask the live process to
// mint a new in-memory recovery code without restarting headscale.
func (a *App) serveControlSocket() {
	sock := a.cfg.ControlSocketPath()
	_ = os.Remove(sock)
	ln, err := net.Listen("unix", sock)
	if err != nil {
		log.Printf("warn: control socket unavailable: %v", err)
		return
	}
	if err := os.Chmod(sock, 0600); err != nil {
		log.Printf("warn: chmod control socket: %v", err)
	}
	log.Printf("recovery control socket ready at %s", sock)
	for {
		conn, err := ln.Accept()
		if err != nil {
			if errors.Is(err, net.ErrClosed) {
				return
			}
			log.Printf("control socket accept: %v", err)
			continue
		}
		go a.handleControlConn(conn)
	}
}

func (a *App) handleControlConn(conn net.Conn) {
	defer conn.Close()
	_ = conn.SetDeadline(time.Now().Add(5 * time.Second))
	buf := make([]byte, 128)
	n, err := conn.Read(buf)
	if err != nil {
		return
	}
	cmd := strings.TrimSpace(string(buf[:n]))
	if cmd != "recovery" {
		_, _ = conn.Write([]byte("unknown command\n"))
		return
	}
	code, expires := a.issueRecovery()
	log.Printf("recovery code regenerated via control socket (valid 5 minutes)")
	_, _ = conn.Write([]byte(formatRecoveryBlock(code, expires)))
}