package main

import (
	"context"
	"encoding/json"
	"fmt"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// Config holds all runtime settings for the all-in-one headnode container.
type Config struct {
	DataDir           string
	TemplatePath      string
	HeadscaleBin      string
	ListenAddr        string
	HeadscaleAddr     string
	MetricsListenAddr string
	GRPCListenAddr    string
	STUNListenAddr    string
	HealthURL         string
	ServerURL         string
	PublicIPv4        string
	PublicIPv6        string
	BaseDomain        string
	TrustedProxiesRaw string
	TrustedProxyList  []string
	TrustedProxyNets  []*net.IPNet
	DerpRegionID      int
	DerpRegionCode    string
	DerpRegionName    string
	BuildInfo         BuildInfo
}

// BuildInfo is written into the image at /etc/headnode-build.json.
type BuildInfo struct {
	BuildID          string `json:"build_id"`
	BuildCommit      string `json:"build_commit"`
	BuildTime        string `json:"build_time"`
	HeadscaleVersion string `json:"headscale_version"`
	Panel            string `json:"panel,omitempty"`
}

func envOr(key, def string) string {
	if v := strings.TrimSpace(os.Getenv(key)); v != "" {
		return v
	}
	return def
}

func loadBuildInfo() BuildInfo {
	info := BuildInfo{BuildID: "dev", BuildCommit: "unknown", BuildTime: "unknown", HeadscaleVersion: "unknown", Panel: "headnode-admin"}
	b, err := os.ReadFile("/etc/headnode-build.json")
	if err == nil {
		_ = json.Unmarshal(b, &info)
	}
	if info.BuildID == "" {
		info.BuildID = "dev"
	}
	if info.BuildCommit == "" {
		info.BuildCommit = "unknown"
	}
	if info.BuildTime == "" {
		info.BuildTime = "unknown"
	}
	if info.HeadscaleVersion == "" {
		info.HeadscaleVersion = "unknown"
	}
	return info
}

func loadConfig() Config {
	cfg := Config{
		DataDir:           envOr("HEADNODE_DATA_DIR", "/var/lib/headscale"),
		TemplatePath:      envOr("HEADNODE_TEMPLATE", "/etc/headnode/config.yaml.tmpl"),
		HeadscaleBin:      envOr("HEADNODE_HEADSCALE_BIN", "/usr/local/bin/headscale"),
		ListenAddr:        envOr("HEADNODE_LISTEN_ADDR", "0.0.0.0:8081"),
		HeadscaleAddr:     envOr("HEADNODE_HEADSCALE_LISTEN_ADDR", "0.0.0.0:8080"),
		MetricsListenAddr: envOr("HEADNODE_METRICS_LISTEN_ADDR", "127.0.0.1:9090"),
		GRPCListenAddr:    envOr("HEADNODE_GRPC_LISTEN_ADDR", "127.0.0.1:50443"),
		STUNListenAddr:    envOr("HEADNODE_STUN_LISTEN_ADDR", "0.0.0.0:3478"),
		HealthURL:         envOr("HEADNODE_HEALTH_URL", ""),
		ServerURL:         strings.TrimRight(envOr("HEADNODE_SERVER_URL", "https://vpn.example.com"), "/"),
		PublicIPv4:        envOr("HEADNODE_PUBLIC_IPV4", ""),
		PublicIPv6:        envOr("HEADNODE_PUBLIC_IPV6", ""),
		BaseDomain:        envOr("HEADNODE_BASE_DOMAIN", "headnode.internal"),
		TrustedProxiesRaw: envOr("HEADNODE_TRUSTED_PROXIES", "172.30.88.0/24,127.0.0.1/32,::1/128"),
		DerpRegionID:      999,
		DerpRegionCode:    envOr("HEADNODE_DERP_REGION_CODE", "headnode"),
		DerpRegionName:    envOr("HEADNODE_DERP_REGION_NAME", "Headnode"),
		BuildInfo:         loadBuildInfo(),
	}
	if v := envOr("HEADNODE_DERP_REGION_ID", ""); v != "" {
		if n, err := strconv.Atoi(v); err == nil && n > 0 && n < 65535 {
			cfg.DerpRegionID = n
		}
	}
	for _, part := range strings.Split(cfg.TrustedProxiesRaw, ",") {
		part = strings.TrimSpace(part)
		if part == "" {
			continue
		}
		_, ipnet, err := net.ParseCIDR(part)
		if err != nil {
			if ip := net.ParseIP(part); ip != nil {
				bits := 32
				if ip.To4() == nil {
					bits = 128
				}
				_, ipnet, err = net.ParseCIDR(fmt.Sprintf("%s/%d", part, bits))
			}
		}
		if err != nil || ipnet == nil {
			log.Printf("warn: ignoring invalid trusted proxy entry %q", part)
			continue
		}
		cfg.TrustedProxyList = append(cfg.TrustedProxyList, ipnet.String())
		cfg.TrustedProxyNets = append(cfg.TrustedProxyNets, ipnet)
	}
	if len(cfg.TrustedProxyList) == 0 {
		cfg.TrustedProxyList = []string{"127.0.0.1/32", "::1/128"}
		_, n4, _ := net.ParseCIDR("127.0.0.1/32")
		_, n6, _ := net.ParseCIDR("::1/128")
		cfg.TrustedProxyNets = []*net.IPNet{n4, n6}
	}
	if cfg.HealthURL == "" {
		host, port, err := net.SplitHostPort(cfg.HeadscaleAddr)
		if err != nil {
			port = "8080"
			host = "0.0.0.0"
		}
		if host == "" || host == "0.0.0.0" || host == "::" {
			host = "127.0.0.1"
		}
		cfg.HealthURL = "http://" + net.JoinHostPort(host, port) + "/health"
	}
	if u, err := url.Parse(cfg.ServerURL); err == nil && u.Host != "" {
		// keep as configured; NPM terminates TLS for this host
	}
	return cfg
}

func (c Config) HeadscaleConfigPath() string {
	return filepath.Join(c.DataDir, "config.yaml")
}

func (c Config) ControlSocketPath() string {
	return filepath.Join(c.DataDir, "admin", "control.sock")
}

func main() {
	log.SetFlags(log.LstdFlags | log.Lmicroseconds)

	if len(os.Args) > 1 {
		switch os.Args[1] {
		case "recovery":
			os.Exit(runRecoveryCLI())
		case "help", "-h", "--help":
			fmt.Println("Usage:")
			fmt.Println("  headnode-admin            start the panel and supervise headscale (container PID 1)")
			fmt.Println("  headnode-admin recovery   ask the running panel for a fresh 5-minute recovery code")
			return
		default:
			fmt.Fprintf(os.Stderr, "unknown command %q\n", os.Args[1])
			os.Exit(2)
		}
	}

	cfg := loadConfig()
	if err := os.MkdirAll(filepath.Join(cfg.DataDir, "admin"), 0700); err != nil {
		log.Fatalf("create data directory: %v", err)
	}
	if err := os.Chmod(cfg.DataDir, 0700); err != nil {
		log.Printf("warn: chmod data directory: %v", err)
	}
	if err := renderHeadscaleConfig(cfg); err != nil {
		log.Fatalf("render headscale config: %v", err)
	}

	hs := newHSClient(cfg.HeadscaleBin, cfg.HeadscaleConfigPath())
	app, err := newApp(cfg, hs)
	if err != nil {
		log.Fatalf("initialise panel: %v", err)
	}

	go app.serveControlSocket()

	// A new code is generated on every panel process start. Old codes die here.
	code, expires := app.issueRecovery()
	fmt.Fprint(os.Stdout, formatRecoveryBlock(code, expires))

	sup := newSupervisor(cfg)
	sup.Start()
	if sup.WaitReady(20 * time.Second) {
		log.Printf("headscale is ready (health=%s)", cfg.HealthURL)
	} else {
		log.Printf("warn: headscale not ready after 20s; panel stays up and /healthz reports degraded until it recovers")
	}

	srv := &http.Server{
		Addr:              cfg.ListenAddr,
		Handler:           app.Handler(),
		ReadHeaderTimeout: 10 * time.Second,
		ReadTimeout:       30 * time.Second,
		WriteTimeout:      30 * time.Second,
		IdleTimeout:       60 * time.Second,
	}
	errCh := make(chan error, 1)
	go func() {
		log.Printf("panel listening on %s (server_url=%s, data_dir=%s)", cfg.ListenAddr, cfg.ServerURL, cfg.DataDir)
		err := srv.ListenAndServe()
		if err == http.ErrServerClosed {
			err = nil
		}
		errCh <- err
	}()

	sigCh := make(chan os.Signal, 2)
	signal.Notify(sigCh, syscall.SIGINT, syscall.SIGTERM)

	select {
	case sig := <-sigCh:
		log.Printf("received %s, shutting down", sig)
	case err := <-errCh:
		if err != nil {
			log.Printf("http server error: %v", err)
		}
	}

	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	_ = srv.Shutdown(ctx)
	cancel()
	sup.Stop()
	log.Printf("headnode stopped")
}