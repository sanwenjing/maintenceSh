package main

import (
	"context"
	"embed"
	"encoding/json"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

var (
	buildVersion = "dev"
	buildCommit  = "unknown"
	buildTime    = "unknown"
)

type Config struct {
	ListenAddr      string
	RegistryURL     string
	RegistryBin     string
	DistDir         string
	ConfigRW        string
	ConfigRO        string
	StorageDir      string
	AdminDataDir    string
	MinFreeMB       int64
	PublicBaseURL   string
	TokenService    string
	TokenIssuer     string
	TokenTTL        time.Duration
	AllowAnonDeploy bool

	RegistryPublicAddr string
}

func envOr(k, def string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return def
}

func loadConfig() Config {
	ttlSec, _ := strconv.Atoi(envOr("TOKEN_TTL", "300"))
	minFree, _ := strconv.ParseInt(envOr("MIN_FREE_MB", "300"), 10, 64)
	cfg := Config{
		ListenAddr:      envOr("LISTEN_ADDR", ":8080"),
		RegistryURL:     strings.TrimRight(envOr("REGISTRY_URL", "http://127.0.0.1:5000"), "/"),
		RegistryBin:     envOr("REGISTRY_BIN", "/bin/registry"),
		DistDir:         envOr("DIST_DIR", "/etc/distribution"),
		StorageDir:      envOr("STORAGE_DIR", "/var/lib/registry"),
		AdminDataDir:    envOr("ADMIN_DATA_DIR", "/var/lib/registry-admin"),
		MinFreeMB:       minFree,
		PublicBaseURL:   strings.TrimRight(envOr("PUBLIC_BASE_URL", "http://127.0.0.1:8080"), "/"),
		TokenService:    envOr("TOKEN_SERVICE", "registry-admin"),
		TokenIssuer:     envOr("TOKEN_ISSUER", "registry-admin"),
		TokenTTL:        time.Duration(ttlSec) * time.Second,
		AllowAnonDeploy: envOr("ALLOW_ANON_DEPLOY", "1") != "0",
		RegistryPublicAddr: envOr("PUBLIC_REGISTRY_ADDR", ""),
	}
	cfg.ConfigRW = filepath.Join(cfg.DistDir, "config.yml")
	cfg.ConfigRO = filepath.Join(cfg.DistDir, "config-readonly.yml")
	return cfg
}

type App struct {
	cfg      Config
	client   *http.Client
	reg      *RegistryProc
	gc       *GCManager
	idx      *IndexCache
	auth     *AuthStore
	projects *ProjectStore
	signer   *Signer
	started  time.Time
	listenAt time.Time

	site            *SiteStore
	codes           *EmailCodeStore
	disc            *DiscoveryStore
	registryVersion string

	createdMu    sync.Mutex
	createdCache map[string]*ImageConfigInfo

	// opMu 串行化会切换 registry 只读/可写或改仓库目录的维护动作（GC、空仓库清理）
	opMu sync.Mutex
}

func main() {
	log.SetFlags(log.LstdFlags | log.Lmicroseconds)
	cfg := loadConfig()
	if err := os.MkdirAll(cfg.AdminDataDir, 0o700); err != nil {
		log.Fatalf("[main] mkdir %s: %v", cfg.AdminDataDir, err)
	}
	for _, d := range []string{filepath.Join(cfg.AdminDataDir, "projects")} {
		if err := os.MkdirAll(d, 0o700); err != nil {
			log.Fatalf("[main] mkdir %s: %v", d, err)
		}
	}

	app := &App{
		cfg:          cfg,
		client:       &http.Client{Timeout: 60 * time.Second},
		started:      time.Now(),
		createdCache: map[string]*ImageConfigInfo{},
	}
	signer, err := loadOrCreateSigner(cfg.AdminDataDir, cfg.TokenIssuer, cfg.TokenService)
	if err != nil {
		log.Fatalf("[main] signer: %v", err)
	}
	app.signer = signer

	if err := app.writeRegistryConfigs(); err != nil {
		log.Fatalf("[main] write registry configs: %v", err)
	}
	app.auth = newAuthStore(cfg.AdminDataDir)
	app.projects = newProjectStore(cfg.AdminDataDir)
	app.site = newSiteStore(cfg.AdminDataDir)
	app.codes = newEmailCodeStore()
	app.disc = newDiscoveryStore(cfg.AdminDataDir)
	app.registryVersion = detectRegistryVersion(cfg.RegistryBin)
	app.reg = newRegistryProc(cfg.RegistryBin, cfg.ConfigRW)
	app.gc = newGCManager(app)
	app.idx = newIndexCache(app, 10*time.Second)

	app.listenAt = time.Now()
	recoverCode := app.auth.startRecovery(app.listenAt)
	log.Printf("[recover] ================================================================")
	log.Printf("[recover] 管理员恢复码: %s", recoverCode)
	log.Printf("[recover] 本次启动有效 5 分钟（至 %s），用一次即作废，只能重置 admin 密码。", app.listenAt.Add(5*time.Minute).Format("2006-01-02 15:04:05"))
	log.Printf("[recover] 用法：先打开 /recover 页面，再 docker restart 本容器，回来看这份日志里的新码")
	log.Printf("[recover] ================================================================")

	srv := &http.Server{Addr: cfg.ListenAddr, Handler: app.buildMux(), ReadHeaderTimeout: 10 * time.Second}
	go func() {
		log.Printf("[admin] registry-admin %s (%s) listening %s, registry=%s, public=%s",
			buildVersion, buildCommit, cfg.ListenAddr, cfg.RegistryURL, cfg.PublicBaseURL)
		if err := srv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
			log.Fatalf("[admin] listen: %v", err)
		}
	}()

	sigCh := make(chan os.Signal, 1)
	signal.Notify(sigCh, syscall.SIGTERM, syscall.SIGINT)
	<-sigCh
	log.Printf("[admin] signal received, shutting down")
	app.reg.stopAndWait(8 * time.Second)
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	_ = srv.Shutdown(ctx)
}

func (a *App) buildMux() *http.ServeMux {
	mux := http.NewServeMux()
	// 免鉴权
	mux.HandleFunc("GET /api/v1/ping", a.handlePing)
	mux.HandleFunc("GET /api/v1/healthz", a.handleHealthz)
	mux.HandleFunc("GET /api/v1/auth/state", a.handleAuthState)
	mux.HandleFunc("POST /api/v1/auth/setup", a.handleAuthSetup)
	mux.HandleFunc("POST /api/v1/auth/login", a.handleAuthLogin)
	mux.HandleFunc("POST /api/v1/auth/logout", a.handleAuthLogout)
	mux.HandleFunc("POST /api/v1/auth/change-password", a.handleAuthChangePassword)
	mux.HandleFunc("POST /api/v1/auth/recover", a.handleAuthRecover)
	mux.HandleFunc("GET /api/v1/auth/recover-info", a.handleRecoverInfo)
	mux.HandleFunc("GET /api/v1/me", a.handleMe)
	mux.HandleFunc("GET /auth/token", a.handleDockerToken)

	// 全站设置（公开读）+ 注册 / 邮箱找回（匿名）
	mux.HandleFunc("GET /api/v1/site", a.handleSitePublic)
	mux.HandleFunc("POST /api/v1/auth/register/send-code", a.handleRegisterSendCode)
	mux.HandleFunc("POST /api/v1/auth/register", a.handleRegister)
	mux.HandleFunc("POST /api/v1/auth/forgot-password/send-code", a.handleForgotSendCode)
	mux.HandleFunc("POST /api/v1/auth/forgot-password/reset", a.handleForgotReset)
	// 登录用户：绑定/修改自己的邮箱
	mux.HandleFunc("POST /api/v1/me/email/send-code", a.needUser(a.handleMeEmailSendCode))
	mux.HandleFunc("POST /api/v1/me/email", a.needUser(a.handleMeEmailBind))

	// 公开站：项目名 {name} 可以是单段（web）或命名空间（alice/notes，API 调用时 URL 编码为 alice%2Fnotes）
	mux.HandleFunc("GET /api/v1/public/projects", a.handlePublicProjects)
	mux.HandleFunc("GET /api/v1/public/projects/{name}", a.handlePublicProject)
	mux.HandleFunc("GET /api/v1/public/projects/{name}/files/{scope}/{path...}", a.handlePublicFile)
	mux.HandleFunc("POST /api/v1/public/projects/{name}/deploy-command", a.handlePublicDeployCommand)

	// 登录用户
	mux.HandleFunc("POST /api/v1/public/projects/{name}/star", a.needUser(a.handlePublicStar))
	mux.HandleFunc("GET /api/v1/overview", a.needUser(a.handleOverview))
	mux.HandleFunc("GET /api/v1/repos", a.needUser(a.handleRepos))
	mux.HandleFunc("GET /api/v1/repos/empty", a.needAdmin(a.handleEmptyRepos))
	mux.HandleFunc("POST /api/v1/repos/cleanup-empty", a.needAdmin(a.handleCleanupEmptyRepos))
	mux.HandleFunc("DELETE /api/v1/repos/{name...}", a.needAdmin(a.handleDeleteEmptyRepo))
	mux.HandleFunc("GET /api/v1/tags", a.needUser(a.handleTags))
	mux.HandleFunc("GET /api/v1/gc", a.needUser(a.handleGC))
	mux.HandleFunc("GET /api/v1/tokens", a.needUser(a.handleTokens))
	mux.HandleFunc("POST /api/v1/tokens", a.needUser(a.handleTokens))
	mux.HandleFunc("POST /api/v1/tokens/{id}/revoke", a.needUser(a.handleTokenRevoke))
	mux.HandleFunc("DELETE /api/v1/tokens/{id}", a.needUser(a.handleTokenDelete))

	// 项目（登录用户；admin 可管理全部，普通用户仅能管理自己的 <用户名>/<项目名>；命名空间名在 URL 中编码为 %2F）
	mux.HandleFunc("POST /api/v1/projects", a.needUser(a.handleProjectCreate))
	mux.HandleFunc("GET /api/v1/my/projects", a.needUser(a.handleMyProjects))
	mux.HandleFunc("GET /api/v1/projects", a.needAdmin(a.handleAdminProjects))
	mux.HandleFunc("GET /api/v1/projects/{name}/files", a.needUser(a.handleAdminFileList))
	mux.HandleFunc("PUT /api/v1/projects/{name}/files/{scope}/{path...}", a.needUser(a.handleFilePut))
	mux.HandleFunc("GET /api/v1/projects/{name}/files/{scope}/{path...}", a.needUser(a.handleFileGet))
	mux.HandleFunc("DELETE /api/v1/projects/{name}/files/{scope}/{path...}", a.needUser(a.handleFileDelete))
	mux.HandleFunc("POST /api/v1/projects/{name}/import", a.needUser(a.handleImport))
	mux.HandleFunc("GET /api/v1/projects/{name}/delete-preview", a.needUser(a.handleProjectDeletePreview))
	mux.HandleFunc("DELETE /api/v1/projects/{name}", a.needUser(a.handleProjectDelete))
	mux.HandleFunc("POST /api/v1/projects/{name}/deploy-command", a.needUser(a.handleAuthDeployCommand))

	// 管理员
	mux.HandleFunc("POST /api/v1/delete", a.needAdmin(a.handleDelete))
	mux.HandleFunc("POST /api/v1/gc", a.needAdmin(a.handleGC))
	mux.HandleFunc("GET /api/v1/users", a.needAdmin(a.handleUsers))
	mux.HandleFunc("POST /api/v1/users", a.needAdmin(a.handleUsers))
	mux.HandleFunc("POST /api/v1/users/{u}/reset-password", a.needAdmin(a.handleUserResetPassword))
	mux.HandleFunc("POST /api/v1/users/{u}/status", a.needAdmin(a.handleUserStatus))
	mux.HandleFunc("POST /api/v1/users/{u}/email", a.needAdmin(a.handleUserEmailSet))
	mux.HandleFunc("DELETE /api/v1/users/{u}", a.needAdmin(a.handleUserDelete))
	mux.HandleFunc("GET /api/v1/audit", a.needAdmin(a.handleAudit))
	// 全站设置（admin 读写）
	mux.HandleFunc("GET /api/v1/site/admin", a.needAdmin(a.handleSiteAdmin))
	mux.HandleFunc("PUT /api/v1/site/admin", a.needAdmin(a.handleSiteAdmin))
	mux.HandleFunc("POST /api/v1/site/test-mail", a.needAdmin(a.handleSiteTestMail))

	// SPA / 文档
	mux.HandleFunc("/", a.handleSPA)
	return mux
}

func okJSON(w http.ResponseWriter, code int, data any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(map[string]any{"ok": true, "data": data})
}

func errJSON(w http.ResponseWriter, status int, code, msg string, details any) {
	em := map[string]any{"code": code, "message": msg}
	if details != nil {
		em["details"] = details
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]any{"ok": false, "error": em})
}

func isWriteMethod(m string) bool {
	switch m {
	case http.MethodGet, http.MethodHead, http.MethodOptions:
		return false
	}
	return true
}

func clientIP(r *http.Request) string {
	host, _, err := net.SplitHostPort(r.RemoteAddr)
	if err != nil {
		return r.RemoteAddr
	}
	return host
}

func csrfOK(r *http.Request) bool {
	if r.Header.Get("X-Requested-With") != "" {
		return true
	}
	for _, v := range []string{r.Header.Get("Origin"), r.Header.Get("Referer")} {
		if v == "" {
			continue
		}
		u, err := url.Parse(v)
		if err != nil {
			continue
		}
		if u.Host == r.Host {
			return true
		}
	}
	return false
}

type AuthCtx struct {
	User  *User
	Token *APIToken
	Kind  string // session | token
}

func (c *AuthCtx) ActorType() string {
	if c.Kind == "token" {
		return "key"
	}
	return "human"
}

func (c *AuthCtx) ActorID() string {
	if c.Kind == "token" {
		return c.Token.ID
	}
	return c.User.Username
}

func (a *App) authCtx(r *http.Request) (*AuthCtx, bool) {
	if c, err := r.Cookie("ra_session"); err == nil && c.Value != "" {
		if u := a.auth.sessionUser(c.Value); u != nil {
			return &AuthCtx{User: u, Kind: "session"}, true
		}
	}
	if ah := r.Header.Get("Authorization"); strings.HasPrefix(ah, "Bearer ") {
		secret := strings.TrimSpace(strings.TrimPrefix(ah, "Bearer "))
		if t, u := a.auth.tokenAuth(secret); t != nil && u != nil {
			return &AuthCtx{User: u, Token: t, Kind: "token"}, true
		}
	}
	return nil, false
}

type authedHandler func(w http.ResponseWriter, r *http.Request, ctx *AuthCtx)

func (a *App) needUser(next authedHandler) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		actx, ok := a.authCtx(r)
		if !ok {
			errJSON(w, http.StatusUnauthorized, "unauthorized", "需要登录或有效的 API 令牌", nil)
			return
		}
		if actx.Kind == "session" && isWriteMethod(r.Method) && !csrfOK(r) {
			errJSON(w, http.StatusForbidden, "forbidden", "CSRF 校验失败（缺少 Origin/Referer 或 X-Requested-With）", nil)
			return
		}
		if actx.Kind == "token" && actx.Token.Scope == "read" && isWriteMethod(r.Method) {
			errJSON(w, http.StatusForbidden, "forbidden", "该令牌只有只读权限", nil)
			return
		}
		next(w, r, actx)
	}
}

func (a *App) needAdmin(next authedHandler) http.HandlerFunc {
	return a.needUser(func(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
		if ctx.User.Role != "admin" {
			errJSON(w, http.StatusForbidden, "forbidden", "需要管理员权限", nil)
			return
		}
		next(w, r, ctx)
	})
}

func (a *App) audit(ctx *AuthCtx, r *http.Request, action, result, detail string) {
	at, aid := "anonymous", "-"
	if ctx != nil {
		at, aid = ctx.ActorType(), ctx.ActorID()
	}
	a.auth.Audit(AuditEntry{ActorType: at, ActorID: aid, IP: clientIP(r), Action: action, Result: result, Detail: detail})
}

func (a *App) handlePing(w http.ResponseWriter, r *http.Request) {
	okJSON(w, http.StatusOK, map[string]any{
		"name":       "registry-admin",
		"version":    buildVersion,
		"commit":     buildCommit,
		"build_time": buildTime,
		"runtime": map[string]any{
			"registry_url":      a.cfg.RegistryURL,
			"storage_dir":       a.cfg.StorageDir,
			"admin_data_dir":    a.cfg.AdminDataDir,
			"listen":            a.cfg.ListenAddr,
			"public_base_url":   a.cfg.PublicBaseURL,
			"registry_addr":     a.cfg.RegistryPublicAddr,
			"min_free_mb":       a.cfg.MinFreeMB,
			"anon_deploy":       a.cfg.AllowAnonDeploy,
			"token_ttl_seconds": int(a.cfg.TokenTTL.Seconds()),
			"started_at":        a.started.Format(time.RFC3339),
		},
	})
}

func (a *App) handleHealthz(w http.ResponseWriter, r *http.Request) {
	regOK := a.registryAlive()
	free, _ := diskStats(a.cfg.StorageDir)
	freeMB := int64(free / 1048576)
	gc := a.gc.Status()
	ok := regOK && freeMB >= a.cfg.MinFreeMB
	code := http.StatusOK
	if !ok {
		code = http.StatusServiceUnavailable
	}
	okJSON(w, code, map[string]any{
		"ok":    ok,
		"build": map[string]string{"version": buildVersion, "commit": buildCommit, "time": buildTime},
		"checks": map[string]any{
			"registry":          regOK,
			"registry_readonly": gc.State == "running",
			"storage_free_mb":   freeMB,
			"min_free_mb":       a.cfg.MinFreeMB,
			"gc_state":          gc.State,
			"token_signer":      a.signer != nil,
		},
	})
}

//go:embed web/index.html
var webIndex []byte

//go:embed web/docs.html
var webDocs []byte

var _ embed.FS

func (a *App) handleSPA(w http.ResponseWriter, r *http.Request) {
	p := r.URL.Path
	if strings.HasPrefix(p, "/api/") || strings.HasPrefix(p, "/auth/") || strings.HasPrefix(p, "/d/") {
		errJSON(w, http.StatusNotFound, "not_found", "not found", nil)
		return
	}
	w.Header().Set("Cache-Control", "no-store")
	if p == "/docs" || p == "/docs/" {
		w.Header().Set("Content-Type", "text/html; charset=utf-8")
		_, _ = w.Write(webDocs)
		return
	}
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	_, _ = w.Write(webIndex)
}