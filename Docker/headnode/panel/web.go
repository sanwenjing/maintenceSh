package main

import (
	"bytes"
	"context"
	"crypto/subtle"
	"embed"
	"encoding/json"
	"errors"
	"fmt"
	"html/template"
	"io"
	"io/fs"
	"log"
	"net"
	"net/http"
	"net/url"
	pathpkg "path"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"
)

//go:embed templates/*.html
var templateFS embed.FS

// App is the all-in-one panel: state, Headscale CLI client and HTTP handlers.
type App struct {
	cfg    Config
	hs     *HSClient
	mu     sync.Mutex
	state  *State
	setupMu sync.Mutex
	rec    recoveryState
	rl     *RateLimiter
	regRL  *DailyLimiter
	flashMu sync.Mutex
	flashes map[string]Flash
	tmpl    map[string]*template.Template
	dummyHash string
}

type ctxKey int

const (
	ctxUser ctxKey = iota
	ctxSessKey
)

func userFromCtx(r *http.Request) *User {
	u, _ := r.Context().Value(ctxUser).(*User)
	return u
}

func sessKeyFromCtx(r *http.Request) string {
	s, _ := r.Context().Value(ctxSessKey).(string)
	return s
}

// ---------- view models ----------

type pageData struct {
	Title            string
	AuthPage         bool
	User             *User
	IsAdmin          bool
	AdminExists      bool
	RegistrationMode string
	ModeLabel        string
	ActiveNav        string
	FlashKind        string
	FlashText        string
	Error            string
	Notice           string
	BuildVersion     string
	ServerURL        string
	Recover          recoverView
	Stats            *dashStats
	Networks         []networkView
	Network          *networkDetail
	NewKey           *keyCreatedView
	Pending          []userView
	Users            []userView
	NewInvite        *inviteView
}

type recoverView struct {
	State        string // active, used, expired, none
	Remaining    int
	ExpiresAtStr string
	NowStr       string
	Disabled     bool
}

type dashStats struct {
	Networks  int
	Users     int
	Pending   int
	ModeLabel string
	OpenMode  bool
}

type networkView struct {
	ID         string
	Name       string
	OwnerName  string
	CreatedAt  string
}

type networkDetail struct {
	ID                string
	Name              string
	OwnerName         string
	HSUser            string
	ServerURL         string
	CreatedAt         string
	IsAdmin           bool
	CanDelete         bool
	Nodes             []nodeView
	Keys              []keyView // active keys only
	HistoryKeys       []keyView // inactive keys, newest first, capped for display
	HistoryTotal      int
	HistoryOlderCount int
	ShowClearConfirm  bool
}

const maxHistoryKeys = 20

type nodeView struct {
	ID         uint64
	Name       string
	IPs        string
	Online     bool
	LastSeen   string
	CreatedAt  string
	MachineKey string
	Routes     []routeView
}

type routeView struct {
	CIDR     string
	Approved bool
	Exit     bool
}

type keyView struct {
	ID          uint64
	MaskedKey   string
	Type        string
	Status      string
	StatusClass string
	CreatedAt   string
	ExpiresAt   string
	Active      bool
}

type keyCreatedView struct {
	NetworkID string
	Key       string
	Type      string
	ExpiresAt string
	Command   string
}

type userView struct {
	ID                string
	Username          string
	Role              string
	RoleLabel         string
	Status            string
	StatusLabel       string
	StatusClass       string
	Note              string
	CreatedAt         string
	SourceIP          string
	InviteExpired     bool
	InviteExpiredText string
}

type inviteView struct {
	Username     string
	Code         string
	ExpiresAt    string
	ActivatePath string
}

func newApp(cfg Config, hs *HSClient) (*App, error) {
	st, err := loadState(cfg.DataDir)
	if err != nil {
		return nil, err
	}
	tmpls, err := parseTemplates()
	if err != nil {
		return nil, err
	}
	dummy, err := hashPassword(randomCodeChars(24))
	if err != nil {
		return nil, err
	}
	return &App{
		cfg:       cfg,
		hs:        hs,
		state:     st,
		rl:        newRateLimiter(),
		regRL:     newDailyLimiter(),
		flashes:   map[string]Flash{},
		tmpl:      tmpls,
		dummyHash: dummy,
	}, nil
}

func parseTemplates() (map[string]*template.Template, error) {
	layout, err := fs.ReadFile(templateFS, "templates/layout.html")
	if err != nil {
		return nil, err
	}
	pages := []string{"setup", "login", "recover", "dashboard", "network", "key_created", "users", "account", "register", "activate", "error"}
	out := make(map[string]*template.Template, len(pages))
	for _, p := range pages {
		body, err := fs.ReadFile(templateFS, "templates/"+p+".html")
		if err != nil {
			return nil, fmt.Errorf("read template %s: %w", p, err)
		}
		t, err := template.New(p).Funcs(template.FuncMap{"fmttime": fmtTime}).Parse(string(layout) + "\n" + string(body))
		if err != nil {
			return nil, fmt.Errorf("parse template %s: %w", p, err)
		}
		out[p] = t
	}
	return out, nil
}

// ---------- small helpers ----------

func fmtTime(t time.Time) string {
	if t.IsZero() || t.Year() < 2000 {
		return "—"
	}
	return t.In(time.Local).Format("2006-01-02 15:04:05")
}

func modeLabel(mode string) string {
	switch mode {
	case registrationClosed:
		return "关闭自助注册"
	case registrationApproval:
		return "需管理员审批"
	case registrationOpen:
		return "开放注册"
	}
	return mode
}

func roleLabel(role string) string {
	if role == "admin" {
		return "根管理员"
	}
	return "普通用户"
}

func userStatusLabel(u *User) string {
	switch u.Status {
	case "active":
		return "正常"
	case "pending":
		return "待审批"
	case "invited":
		if !u.InviteExpires.IsZero() && !time.Now().Before(u.InviteExpires) {
			return "待激活（激活码已过期）"
		}
		return "待激活"
	case "disabled":
		return "已停用"
	}
	return u.Status
}

func userStatusClass(u *User) string {
	switch u.Status {
	case "active":
		return "green"
	case "pending":
		return "amber"
	case "invited":
		if !u.InviteExpires.IsZero() && !time.Now().Before(u.InviteExpires) {
			return "gray"
		}
		return "blue"
	case "disabled":
		return "gray"
	}
	return "gray"
}

// ---------- middleware & HTTP plumbing ----------

func (a *App) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", a.handleHealthz)
	mux.HandleFunc("GET /{$}", a.handleRoot)
	mux.HandleFunc("GET /admin", func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, "/admin/", http.StatusFound)
	})

	mux.HandleFunc("GET /admin/setup", a.handleSetupGet)
	mux.HandleFunc("POST /admin/setup", a.handleSetupPost)
	mux.HandleFunc("GET /admin/login", a.handleLoginGet)
	mux.HandleFunc("POST /admin/login", a.handleLoginPost)
	mux.HandleFunc("POST /admin/logout", a.handleLogoutPost)
	mux.HandleFunc("GET /admin/recover", a.handleRecoverGet)
	mux.HandleFunc("POST /admin/recover", a.handleRecoverPost)
	mux.HandleFunc("GET /admin/register", a.handleRegisterGet)
	mux.HandleFunc("POST /admin/register", a.handleRegisterPost)
	mux.HandleFunc("GET /admin/activate", a.handleActivateGet)
	mux.HandleFunc("POST /admin/activate", a.handleActivatePost)

	mux.HandleFunc("GET /admin/{$}", a.auth(a.handleDashboard))
	mux.HandleFunc("POST /admin/networks", a.auth(a.handleNetworkCreate))
	mux.HandleFunc("GET /admin/networks/{id}", a.auth(a.handleNetworkDetail))
	mux.HandleFunc("POST /admin/networks/{id}/rename", a.auth(a.handleNetworkRename))
	mux.HandleFunc("POST /admin/networks/{id}/delete", a.auth(a.handleNetworkDelete))
	mux.HandleFunc("POST /admin/networks/{id}/routes", a.auth(a.handleRouteToggle))
	mux.HandleFunc("POST /admin/networks/{id}/nodes/delete", a.auth(a.handleNodeDelete))
	mux.HandleFunc("POST /admin/networks/{id}/keys", a.auth(a.handleKeyCreate))
	mux.HandleFunc("POST /admin/networks/{id}/keys/expire", a.auth(a.handleKeyExpire))
	mux.HandleFunc("POST /admin/networks/{id}/keys/delete", a.auth(a.handleKeyDelete))
	mux.HandleFunc("GET /admin/networks/{id}/keys/clear", a.auth(a.handleKeysClearConfirm))
	mux.HandleFunc("POST /admin/networks/{id}/keys/clear", a.auth(a.handleKeysClear))
	mux.HandleFunc("POST /admin/networks/{id}/auth", a.auth(a.handleAuthAction))

	mux.HandleFunc("GET /admin/users", a.auth(a.adminOnly(a.handleUsersGet)))
	mux.HandleFunc("POST /admin/users/mode", a.auth(a.adminOnly(a.handleModePost)))
	mux.HandleFunc("POST /admin/users/create", a.auth(a.adminOnly(a.handleUserCreate)))
	mux.HandleFunc("POST /admin/users/{id}/approve", a.auth(a.adminOnly(a.handleUserApprove)))
	mux.HandleFunc("POST /admin/users/{id}/reject", a.auth(a.adminOnly(a.handleUserReject)))
	mux.HandleFunc("POST /admin/users/{id}/disable", a.auth(a.adminOnly(a.handleUserDisable)))
	mux.HandleFunc("POST /admin/users/{id}/enable", a.auth(a.adminOnly(a.handleUserEnable)))
	mux.HandleFunc("POST /admin/users/{id}/invite", a.auth(a.adminOnly(a.handleUserInvite)))

	mux.HandleFunc("GET /admin/account", a.auth(a.handleAccountGet))
	mux.HandleFunc("POST /admin/account/password", a.auth(a.handlePasswordChange))

	return a.wrap(mux)
}

func (a *App) wrap(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("X-Frame-Options", "DENY")
		w.Header().Set("Referrer-Policy", "same-origin")
		w.Header().Set("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
		if r.Method == http.MethodPost {
			r.Body = http.MaxBytesReader(w, r.Body, 1<<20)
		}
		p := r.URL.Path
		if strings.HasPrefix(p, "/admin") {
			if r.Method == http.MethodPost && !a.checkCSRF(r) {
				a.renderError(w, r, http.StatusForbidden, "请求来源校验失败，请刷新页面后重试。", nil)
				return
			}
			a.mu.Lock()
			adminExists := a.adminExistsLocked()
			a.mu.Unlock()
			if !adminExists && p != "/admin/setup" {
				http.Redirect(w, r, "/admin/setup", http.StatusFound)
				return
			}
			if adminExists && p == "/admin/setup" && r.Method == http.MethodGet {
				http.Redirect(w, r, "/admin/login", http.StatusFound)
				return
			}
		}
		next.ServeHTTP(w, r)
	})
}

func (a *App) isTrustedRemote(r *http.Request) bool {
	host, _, err := net.SplitHostPort(r.RemoteAddr)
	if err != nil {
		host = r.RemoteAddr
	}
	ip := net.ParseIP(strings.TrimSpace(host))
	if ip == nil {
		return false
	}
	for _, n := range a.cfg.TrustedProxyNets {
		if n.Contains(ip) {
			return true
		}
	}
	return false
}

func (a *App) clientIP(r *http.Request) string {
	host, _, err := net.SplitHostPort(r.RemoteAddr)
	if err != nil {
		host = r.RemoteAddr
	}
	host = strings.TrimSpace(host)
	if a.isTrustedRemote(r) {
		if xff := r.Header.Get("X-Forwarded-For"); xff != "" {
			parts := strings.Split(xff, ",")
			for i := len(parts) - 1; i >= 0; i-- {
				v := strings.TrimSpace(parts[i])
				if net.ParseIP(v) != nil {
					return v
				}
			}
		}
		if xr := strings.TrimSpace(r.Header.Get("X-Real-IP")); net.ParseIP(xr) != nil {
			return xr
		}
	}
	return host
}

func (a *App) isHTTPS(r *http.Request) bool {
	if r.TLS != nil {
		return true
	}
	if a.isTrustedRemote(r) {
		proto := strings.TrimSpace(strings.Split(r.Header.Get("X-Forwarded-Proto"), ",")[0])
		if strings.EqualFold(proto, "https") {
			return true
		}
	}
	return false
}

func (a *App) allowedCSRFHosts(r *http.Request) map[string]bool {
	hosts := map[string]bool{}
	add := func(h string) {
		h = strings.ToLower(strings.TrimSpace(h))
		if h != "" {
			hosts[h] = true
		}
	}
	add(r.Host)
	if a.isTrustedRemote(r) {
		if v := r.Header.Get("X-Forwarded-Host"); v != "" {
			add(strings.Split(v, ",")[0])
		}
	}
	if u, err := url.Parse(a.cfg.ServerURL); err == nil {
		add(u.Host)
	}
	return hosts
}

func (a *App) checkCSRF(r *http.Request) bool {
	hosts := a.allowedCSRFHosts(r)
	check := func(raw string) bool {
		u, err := url.Parse(strings.TrimSpace(raw))
		if err != nil || u.Host == "" {
			return false
		}
		return hosts[strings.ToLower(u.Host)]
	}
	if origin := r.Header.Get("Origin"); origin != "" {
		return check(origin)
	}
	if referer := r.Header.Get("Referer"); referer != "" {
		return check(referer)
	}
	return strings.EqualFold(strings.TrimSpace(r.Header.Get("X-Requested-With")), "headnode-admin")
}

func (a *App) setSessionCookie(w http.ResponseWriter, r *http.Request, token string) {
	http.SetCookie(w, &http.Cookie{
		Name:     sessionCookieName,
		Value:    token,
		Path:     "/admin",
		HttpOnly: true,
		SameSite: http.SameSiteLaxMode,
		Secure:   a.isHTTPS(r),
		MaxAge:   int(sessionTTL.Seconds()),
	})
}

func (a *App) clearSessionCookie(w http.ResponseWriter, r *http.Request) {
	http.SetCookie(w, &http.Cookie{
		Name:     sessionCookieName,
		Value:    "",
		Path:     "/admin",
		HttpOnly: true,
		SameSite: http.SameSiteLaxMode,
		Secure:   a.isHTTPS(r),
		MaxAge:   -1,
	})
}

func (a *App) cookieToken(r *http.Request) string {
	c, err := r.Cookie(sessionCookieName)
	if err != nil {
		return ""
	}
	return c.Value
}

func (a *App) currentSession(r *http.Request) (*User, string, bool) {
	return a.sessionUser(a.cookieToken(r))
}

func (a *App) auth(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		token := a.cookieToken(r)
		if token == "" {
			http.Redirect(w, r, "/admin/login", http.StatusFound)
			return
		}
		user, skey, ok := a.sessionUser(token)
		if !ok {
			a.clearSessionCookie(w, r)
			http.Redirect(w, r, "/admin/login", http.StatusFound)
			return
		}
		ctx := context.WithValue(r.Context(), ctxUser, user)
		ctx = context.WithValue(ctx, ctxSessKey, skey)
		next(w, r.WithContext(ctx))
	}
}

func (a *App) adminOnly(next http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		u := userFromCtx(r)
		if u == nil {
			http.Redirect(w, r, "/admin/login", http.StatusFound)
			return
		}
		if u.Role != "admin" {
			a.renderError(w, r, http.StatusForbidden, "只有根管理员可以访问该页面。", u)
			return
		}
		next(w, r)
	}
}

func (a *App) basePage(r *http.Request, title string) pageData {
	u := userFromCtx(r)
	a.mu.Lock()
	adminExists := a.adminExistsLocked()
	mode := a.state.RegistrationMode
	a.mu.Unlock()
	return pageData{
		Title:            title,
		User:             copyUser(u),
		IsAdmin:          u != nil && u.Role == "admin",
		AdminExists:      adminExists,
		RegistrationMode: mode,
		ModeLabel:        modeLabel(mode),
		BuildVersion:     a.cfg.BuildInfo.BuildID,
		ServerURL:        a.cfg.ServerURL,
	}
}

func (a *App) render(w http.ResponseWriter, r *http.Request, status int, name string, data pageData) {
	t, ok := a.tmpl[name]
	if !ok {
		http.Error(w, "template missing", http.StatusInternalServerError)
		return
	}
	if data.Title == "" {
		data.Title = "Headnode"
	}
	if data.BuildVersion == "" {
		data.BuildVersion = a.cfg.BuildInfo.BuildID
	}
	if data.FlashText == "" {
		if skey := sessKeyFromCtx(r); skey != "" {
			if f, ok := a.popFlash(skey); ok {
				data.FlashKind = f.Kind
				data.FlashText = f.Text
			}
		}
	}
	var buf bytes.Buffer
	if err := t.ExecuteTemplate(&buf, "layout", data); err != nil {
		log.Printf("render template %s: %v", name, err)
		http.Error(w, "内部页面渲染错误", http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_, _ = w.Write(buf.Bytes())
}

func (a *App) renderError(w http.ResponseWriter, r *http.Request, status int, msg string, user *User) {
	d := a.basePage(r, "出错了")
	if user != nil {
		d.User = copyUser(user)
		d.IsAdmin = user.Role == "admin"
	}
	d.AuthPage = d.User == nil
	d.Error = msg
	a.render(w, r, status, "error", d)
}

func (a *App) redirectFlash(w http.ResponseWriter, r *http.Request, to, kind, text string) {
	a.setFlash(sessKeyFromCtx(r), kind, text)
	http.Redirect(w, r, to, http.StatusFound)
}

// ---------- public/health handlers ----------

func (a *App) handleRoot(w http.ResponseWriter, r *http.Request) {
	http.Redirect(w, r, "/admin/", http.StatusFound)
}

type healthResponse struct {
	Status           string `json:"status"`
	Service          string `json:"service"`
	Build            string `json:"build"`
	Commit           string `json:"commit"`
	HeadscaleVersion string `json:"headscale_version"`
	HeadscaleOK      bool   `json:"headscale_ok"`
	DataDirFreeMB    int64  `json:"data_dir_free_mb"`
	RegistrationMode string `json:"registration_mode"`
	Time             string `json:"time"`
}

func (a *App) handleHealthz(w http.ResponseWriter, r *http.Request) {
	h := healthResponse{
		Status:           "degraded",
		Service:          "headnode-admin",
		Build:            a.cfg.BuildInfo.BuildID,
		Commit:           a.cfg.BuildInfo.BuildCommit,
		HeadscaleVersion: a.cfg.BuildInfo.HeadscaleVersion,
		Time:             time.Now().Format(time.RFC3339),
	}
	client := &http.Client{Timeout: 1200 * time.Millisecond}
	resp, err := client.Get(a.cfg.HealthURL)
	if err == nil {
		body, _ := io.ReadAll(io.LimitReader(resp.Body, 256))
		resp.Body.Close()
		if resp.StatusCode == http.StatusOK && strings.Contains(string(body), "pass") {
			h.HeadscaleOK = true
		}
	}
	var st syscall.Statfs_t
	if err := syscall.Statfs(a.cfg.DataDir, &st); err == nil {
		h.DataDirFreeMB = int64(uint64(st.Bavail) * uint64(st.Bsize) / (1024 * 1024))
	} else {
		h.DataDirFreeMB = -1
	}
	a.mu.Lock()
	h.RegistrationMode = a.state.RegistrationMode
	a.mu.Unlock()
	if h.HeadscaleOK && h.DataDirFreeMB >= 20 {
		h.Status = "ok"
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	if h.Status != "ok" {
		w.WriteHeader(http.StatusServiceUnavailable)
	}
	_ = json.NewEncoder(w).Encode(h)
}

// ---------- setup ----------

func (a *App) handleSetupGet(w http.ResponseWriter, r *http.Request) {
	d := a.basePage(r, "初始化")
	d.AuthPage = true
	a.render(w, r, http.StatusOK, "setup", d)
}

func (a *App) handleSetupPost(w http.ResponseWriter, r *http.Request) {
	_ = r.ParseForm()
	password := r.PostFormValue("password")
	confirm := r.PostFormValue("confirm")
	d := a.basePage(r, "初始化")
	d.AuthPage = true

	if password != confirm {
		d.Error = "两次输入的密码不一致。"
		a.render(w, r, http.StatusBadRequest, "setup", d)
		return
	}
	if err := validatePassword(password); err != nil {
		d.Error = err.Error()
		a.render(w, r, http.StatusBadRequest, "setup", d)
		return
	}

	a.setupMu.Lock()
	defer a.setupMu.Unlock()

	a.mu.Lock()
	exists := a.adminExistsLocked()
	a.mu.Unlock()
	if exists {
		d.Error = "管理员已设置完成，请直接登录。"
		a.render(w, r, http.StatusConflict, "setup", d)
		return
	}

	netID, err := a.generateNetworkID()
	if err != nil {
		d.Error = "生成网络标识失败：" + err.Error()
		a.render(w, r, http.StatusInternalServerError, "setup", d)
		return
	}
	if err := a.hs.CreateUser(r.Context(), netID); err != nil {
		d.Error = "初始化默认网络失败（Headscale 可能尚未就绪，请稍后重试）：" + err.Error()
		a.render(w, r, http.StatusBadGateway, "setup", d)
		return
	}
	hash, err := hashPassword(password)
	if err != nil {
		_ = a.hs.DestroyNetworkUser(context.Background(), netID)
		d.Error = "生成密码哈希失败：" + err.Error()
		a.render(w, r, http.StatusInternalServerError, "setup", d)
		return
	}
	now := time.Now()
	admin := &User{ID: "admin", Username: "admin", Role: "admin", Status: "active", PasswordHash: hash, CreatedAt: now, UpdatedAt: now}
	net := &Network{ID: netID, Name: "默认网络", OwnerID: "admin", HSUser: netID, CreatedAt: now}

	a.mu.Lock()
	if a.adminExistsLocked() {
		a.mu.Unlock()
		_ = a.hs.DestroyNetworkUser(context.Background(), netID)
		d.Error = "管理员已设置完成，请直接登录。"
		a.render(w, r, http.StatusConflict, "setup", d)
		return
	}
	a.state.Users = append(a.state.Users, admin)
	a.state.Networks = append(a.state.Networks, net)
	a.state.RegistrationMode = registrationApproval
	err = a.saveStateLocked()
	a.mu.Unlock()
	if err != nil {
		_ = a.hs.DestroyNetworkUser(context.Background(), netID)
		d.Error = "保存初始化状态失败：" + err.Error()
		a.render(w, r, http.StatusInternalServerError, "setup", d)
		return
	}

	token, err := a.createSession(admin.ID)
	if err != nil {
		log.Printf("warn: create setup session: %v", err)
		http.Redirect(w, r, "/admin/login", http.StatusFound)
		return
	}
	a.setSessionCookie(w, r, token)
	log.Printf("audit action=setup actor=admin ip=%s result=ok", a.clientIP(r))
	http.Redirect(w, r, "/admin/", http.StatusFound)
}

func (a *App) generateNetworkID() (string, error) {
	for i := 0; i < 12; i++ {
		h, err := randomHex(4)
		if err != nil {
			return "", err
		}
		id := "net-" + h
		a.mu.Lock()
		exists := a.findNetworkLocked(id) != nil
		a.mu.Unlock()
		if !exists {
			return id, nil
		}
	}
	return "", errors.New("无法生成唯一的网络标识")
}

// ---------- login/logout ----------

func (a *App) handleLoginGet(w http.ResponseWriter, r *http.Request) {
	if _, _, ok := a.currentSession(r); ok {
		http.Redirect(w, r, "/admin/", http.StatusFound)
		return
	}
	d := a.basePage(r, "登录")
	d.AuthPage = true
	switch r.URL.Query().Get("msg") {
	case "recovered":
		d.Notice = "管理员密码已重置，请使用新密码登录。"
	case "activated":
		d.Notice = "账号已激活，请登录。"
	case "registered":
		d.Notice = "注册成功，请登录。"
	case "loggedout":
		d.Notice = "已退出登录。"
	}
	a.render(w, r, http.StatusOK, "login", d)
}

func (a *App) handleLoginPost(w http.ResponseWriter, r *http.Request) {
	_ = r.ParseForm()
	username := strings.ToLower(strings.TrimSpace(r.PostFormValue("username")))
	password := r.PostFormValue("password")
	ip := a.clientIP(r)
	key := "login:" + ip

	d := a.basePage(r, "登录")
	d.AuthPage = true
	if ok, retry := a.rl.Check(key); !ok {
		w.Header().Set("Retry-After", strconv.Itoa(retry))
		d.Error = fmt.Sprintf("尝试次数过多，请在 %d 秒后重试。", retry)
		a.render(w, r, http.StatusTooManyRequests, "login", d)
		return
	}

	a.mu.Lock()
	u := a.findUserByUsernameLocked(username)
	var uc *User
	if u != nil {
		uc = copyUser(u)
	}
	a.mu.Unlock()

	valid := false
	if uc != nil && uc.PasswordHash != "" {
		valid = verifyPassword(uc.PasswordHash, password)
	} else {
		_ = verifyPassword(a.dummyHash, password)
	}
	if !valid {
		a.rl.Fail(key)
		log.Printf("audit action=login actor=%q ip=%s result=fail", username, ip)
		d.Error = "用户名或密码错误。"
		a.render(w, r, http.StatusUnauthorized, "login", d)
		return
	}

	switch uc.Status {
	case "pending":
		d.Error = "账号正在等待管理员批准，请批准后再登录。"
		a.render(w, r, http.StatusForbidden, "login", d)
		return
	case "invited":
		d.Error = "账号尚未激活，请使用管理员提供的激活码完成激活。"
		a.render(w, r, http.StatusForbidden, "login", d)
		return
	case "disabled":
		d.Error = "账号已停用，请联系管理员。"
		a.render(w, r, http.StatusForbidden, "login", d)
		return
	case "active":
	default:
		d.Error = "账号当前不可用。"
		a.render(w, r, http.StatusForbidden, "login", d)
		return
	}

	a.rl.Reset(key)
	token, err := a.createSession(uc.ID)
	if err != nil {
		log.Printf("create session: %v", err)
		d.Error = "创建会话失败，请稍后重试。"
		a.render(w, r, http.StatusInternalServerError, "login", d)
		return
	}
	a.setSessionCookie(w, r, token)
	log.Printf("audit action=login actor=%s ip=%s result=ok", uc.Username, ip)
	http.Redirect(w, r, "/admin/", http.StatusFound)
}

func (a *App) handleLogoutPost(w http.ResponseWriter, r *http.Request) {
	if token := a.cookieToken(r); token != "" {
		a.deleteSessionByToken(token)
	}
	a.clearSessionCookie(w, r)
	http.Redirect(w, r, "/admin/login?msg=loggedout", http.StatusFound)
}

// ---------- recovery ----------

func (a *App) buildRecoverView() recoverView {
	st, rem, exp := a.recoveryStatus()
	rv := recoverView{State: st, Remaining: rem, Disabled: st != "active", NowStr: fmtTime(time.Now())}
	if !exp.IsZero() {
		rv.ExpiresAtStr = fmtTime(exp)
	}
	return rv
}

func (a *App) handleRecoverGet(w http.ResponseWriter, r *http.Request) {
	d := a.basePage(r, "重置管理员密码")
	d.AuthPage = true
	d.Recover = a.buildRecoverView()
	a.render(w, r, http.StatusOK, "recover", d)
}

func (a *App) handleRecoverPost(w http.ResponseWriter, r *http.Request) {
	_ = r.ParseForm()
	code := r.PostFormValue("code")
	pw := r.PostFormValue("new_password")
	confirm := r.PostFormValue("confirm")
	ip := a.clientIP(r)
	key := "recover:" + ip

	d := a.basePage(r, "重置管理员密码")
	d.AuthPage = true
	d.Recover = a.buildRecoverView()

	if ok, retry := a.rl.Check(key); !ok {
		w.Header().Set("Retry-After", strconv.Itoa(retry))
		d.Error = fmt.Sprintf("尝试次数过多，请在 %d 秒后重试。", retry)
		a.render(w, r, http.StatusTooManyRequests, "recover", d)
		return
	}
	if err := validatePassword(pw); err != nil {
		d.Error = err.Error()
		a.render(w, r, http.StatusBadRequest, "recover", d)
		return
	}
	if pw != confirm {
		d.Error = "两次输入的新密码不一致。"
		a.render(w, r, http.StatusBadRequest, "recover", d)
		return
	}
	hash, err := hashPassword(pw)
	if err != nil {
		d.Error = "生成密码哈希失败：" + err.Error()
		a.render(w, r, http.StatusInternalServerError, "recover", d)
		return
	}
	status, err := a.resetAdminWithRecovery(code, hash)
	d.Recover = a.buildRecoverView()
	switch status {
	case "ok":
		a.rl.Reset(key)
		log.Printf("audit action=recover actor=admin ip=%s result=ok", ip)
		http.Redirect(w, r, "/admin/login?msg=recovered", http.StatusFound)
	case "invalid":
		a.rl.Fail(key)
		log.Printf("audit action=recover actor=admin ip=%s result=fail", ip)
		d.Error = "恢复码不正确。"
		a.render(w, r, http.StatusBadRequest, "recover", d)
	case "used":
		d.Error = "本次启动的恢复码已经使用过，不能再次使用。"
		a.render(w, r, http.StatusBadRequest, "recover", d)
	case "expired":
		d.Error = "本次启动的恢复码已经过期，请重新生成。"
		a.render(w, r, http.StatusBadRequest, "recover", d)
	case "missing":
		d.Error = "当前没有可用的恢复码，请重启容器或执行 docker exec headnode headnode-admin recovery。"
		a.render(w, r, http.StatusBadRequest, "recover", d)
	default:
		log.Printf("recover reset failed: %v", err)
		if err != nil {
			d.Error = "重置密码失败：" + err.Error()
		} else {
			d.Error = "重置密码失败。"
		}
		a.render(w, r, http.StatusInternalServerError, "recover", d)
	}
}

// ---------- self registration & activation ----------

func (a *App) handleRegisterGet(w http.ResponseWriter, r *http.Request) {
	if _, _, ok := a.currentSession(r); ok {
		http.Redirect(w, r, "/admin/", http.StatusFound)
		return
	}
	d := a.basePage(r, "注册")
	d.AuthPage = true
	a.render(w, r, http.StatusOK, "register", d)
}

func (a *App) handleRegisterPost(w http.ResponseWriter, r *http.Request) {
	_ = r.ParseForm()
	d := a.basePage(r, "注册")
	d.AuthPage = true

	a.mu.Lock()
	mode := a.state.RegistrationMode
	a.mu.Unlock()
	if mode == registrationClosed {
		d.Error = "当前已关闭自助注册，请联系管理员添加账号。"
		a.render(w, r, http.StatusForbidden, "register", d)
		return
	}

	ip := a.clientIP(r)
	limit := 3
	if mode == registrationOpen {
		limit = 5
	}
	if ok, retry := a.regRL.Allow("reg:"+ip, limit, 24*time.Hour); !ok {
		d.Error = fmt.Sprintf("该来源今日注册次数已达上限，请在约 %d 小时后重试。", retry/3600+1)
		a.render(w, r, http.StatusTooManyRequests, "register", d)
		return
	}

	rawUser := r.PostFormValue("username")
	pw := r.PostFormValue("password")
	confirm := r.PostFormValue("confirm")
	note := strings.TrimSpace(r.PostFormValue("note"))

	username, err := validateUsername(rawUser)
	if err != nil {
		d.Error = err.Error()
		a.render(w, r, http.StatusBadRequest, "register", d)
		return
	}
	if len([]rune(note)) > 120 {
		d.Error = "备注最多 120 个字符。"
		a.render(w, r, http.StatusBadRequest, "register", d)
		return
	}
	if pw != confirm {
		d.Error = "两次输入的密码不一致。"
		a.render(w, r, http.StatusBadRequest, "register", d)
		return
	}
	if err := validatePassword(pw); err != nil {
		d.Error = err.Error()
		a.render(w, r, http.StatusBadRequest, "register", d)
		return
	}
	hash, err := hashPassword(pw)
	if err != nil {
		d.Error = "生成密码哈希失败：" + err.Error()
		a.render(w, r, http.StatusInternalServerError, "register", d)
		return
	}
	idHex, err := randomHex(6)
	if err != nil {
		d.Error = "生成账号标识失败：" + err.Error()
		a.render(w, r, http.StatusInternalServerError, "register", d)
		return
	}

	now := time.Now()
	a.mu.Lock()
	mode = a.state.RegistrationMode
	if mode == registrationClosed {
		a.mu.Unlock()
		d.Error = "当前已关闭自助注册，请联系管理员添加账号。"
		a.render(w, r, http.StatusForbidden, "register", d)
		return
	}
	// prune pending applications older than 7 days
	kept := a.state.Users[:0]
	pruned := false
	for _, u := range a.state.Users {
		if u.Status == "pending" && now.Sub(u.CreatedAt) > pendingTTL {
			pruned = true
			continue
		}
		kept = append(kept, u)
	}
	a.state.Users = kept
	if a.findUserByUsernameLocked(username) != nil {
		if pruned {
			_ = a.saveStateLocked()
		}
		a.mu.Unlock()
		d.Error = "该用户名已被使用，请换一个。"
		a.render(w, r, http.StatusConflict, "register", d)
		return
	}
	pendingCount := 0
	for _, u := range a.state.Users {
		if u.Status == "pending" {
			pendingCount++
		}
	}
	if mode == registrationApproval && pendingCount >= 20 {
		if pruned {
			_ = a.saveStateLocked()
		}
		a.mu.Unlock()
		d.Error = "待审批申请已达上限，请稍后再试或联系管理员。"
		a.render(w, r, http.StatusTooManyRequests, "register", d)
		return
	}
	status := "pending"
	if mode == registrationOpen {
		status = "active"
	}
	u := &User{
		ID:           "u-" + idHex,
		Username:     username,
		Role:         "user",
		Status:       status,
		PasswordHash: hash,
		Note:         note,
		SourceIP:     ip,
		CreatedAt:    now,
		UpdatedAt:    now,
	}
	a.state.Users = append(a.state.Users, u)
	err = a.saveStateLocked()
	a.mu.Unlock()
	if err != nil {
		d.Error = "保存注册信息失败，请稍后重试。"
		a.render(w, r, http.StatusInternalServerError, "register", d)
		return
	}
	log.Printf("audit action=register actor=%s ip=%s mode=%s result=%s", username, ip, mode, status)
	if status == "pending" {
		d.Title = "申请已提交"
		d.Notice = "注册申请已提交，请等待根管理员批准。批准后再使用该账号登录。"
		a.render(w, r, http.StatusOK, "register", d)
		return
	}
	http.Redirect(w, r, "/admin/login?msg=registered", http.StatusFound)
}

func (a *App) handleActivateGet(w http.ResponseWriter, r *http.Request) {
	if _, _, ok := a.currentSession(r); ok {
		http.Redirect(w, r, "/admin/", http.StatusFound)
		return
	}
	d := a.basePage(r, "激活账号")
	d.AuthPage = true
	a.render(w, r, http.StatusOK, "activate", d)
}

func (a *App) handleActivatePost(w http.ResponseWriter, r *http.Request) {
	_ = r.ParseForm()
	username := strings.ToLower(strings.TrimSpace(r.PostFormValue("username")))
	code := r.PostFormValue("code")
	pw := r.PostFormValue("password")
	confirm := r.PostFormValue("confirm")
	d := a.basePage(r, "激活账号")
	d.AuthPage = true

	if pw != confirm {
		d.Error = "两次输入的密码不一致。"
		a.render(w, r, http.StatusBadRequest, "activate", d)
		return
	}
	if err := validatePassword(pw); err != nil {
		d.Error = err.Error()
		a.render(w, r, http.StatusBadRequest, "activate", d)
		return
	}
	hash, err := hashPassword(pw)
	if err != nil {
		d.Error = "生成密码哈希失败：" + err.Error()
		a.render(w, r, http.StatusInternalServerError, "activate", d)
		return
	}
	now := time.Now()
	a.mu.Lock()
	u := a.findUserByUsernameLocked(username)
	if u == nil || u.Role != "user" || u.Status != "invited" || u.InviteHash == "" || u.InviteExpires.IsZero() || !now.Before(u.InviteExpires) {
		a.mu.Unlock()
		d.Error = "激活信息无效，或激活码已过期。请联系管理员重新生成激活码。"
		a.render(w, r, http.StatusBadRequest, "activate", d)
		return
	}
	want := inviteHash(code)
	if subtle.ConstantTimeCompare([]byte(want), []byte(u.InviteHash)) != 1 {
		a.mu.Unlock()
		d.Error = "激活信息无效，或激活码已过期。请联系管理员重新生成激活码。"
		a.render(w, r, http.StatusBadRequest, "activate", d)
		return
	}
	u.PasswordHash = hash
	u.Status = "active"
	u.InviteHash = ""
	u.InviteExpires = time.Time{}
	u.UpdatedAt = now
	err = a.saveStateLocked()
	a.mu.Unlock()
	if err != nil {
		d.Error = "保存激活状态失败，请稍后重试。"
		a.render(w, r, http.StatusInternalServerError, "activate", d)
		return
	}
	log.Printf("audit action=activate actor=%s ip=%s result=ok", u.Username, a.clientIP(r))
	http.Redirect(w, r, "/admin/login?msg=activated", http.StatusFound)
}

// ---------- dashboard & networks ----------

func (a *App) buildDashboardPage(r *http.Request, errMsg string) pageData {
	d := a.basePage(r, "控制台")
	d.ActiveNav = "dashboard"
	d.Error = errMsg
	user := userFromCtx(r)
	if user == nil {
		return d
	}
	a.mu.Lock()
	nets := a.networksForLocked(user)
	sort.SliceStable(nets, func(i, j int) bool { return nets[i].CreatedAt.After(nets[j].CreatedAt) })
	views := make([]networkView, 0, len(nets))
	for _, n := range nets {
		owner := "未知用户"
		if o := a.findUserByIDLocked(n.OwnerID); o != nil {
			owner = o.Username
		}
		views = append(views, networkView{ID: n.ID, Name: n.Name, OwnerName: owner, CreatedAt: fmtTime(n.CreatedAt)})
	}
	stats := &dashStats{Networks: len(views), ModeLabel: modeLabel(a.state.RegistrationMode), OpenMode: a.state.RegistrationMode == registrationOpen}
	if user.Role == "admin" {
		for _, u := range a.state.Users {
			switch u.Status {
			case "active":
				if u.Role == "user" {
					stats.Users++
				}
			case "pending":
				stats.Pending++
			}
		}
	}
	a.mu.Unlock()
	d.Networks = views
	d.Stats = stats
	return d
}

func (a *App) handleDashboard(w http.ResponseWriter, r *http.Request) {
	a.render(w, r, http.StatusOK, "dashboard", a.buildDashboardPage(r, ""))
}

func (a *App) handleNetworkCreate(w http.ResponseWriter, r *http.Request) {
	_ = r.ParseForm()
	user := userFromCtx(r)
	name := strings.TrimSpace(r.PostFormValue("name"))
	fail := func(status int, msg string) {
		a.render(w, r, status, "dashboard", a.buildDashboardPage(r, msg))
	}
	if n := len([]rune(name)); n < 1 || n > 40 {
		fail(http.StatusBadRequest, "网络名称需为 1–40 个字符。")
		return
	}
	if strings.ContainsAny(name, "\r\n\t") {
		fail(http.StatusBadRequest, "网络名称不能包含换行或制表符。")
		return
	}
	a.mu.Lock()
	owned := 0
	for _, n := range a.state.Networks {
		if n.OwnerID == user.ID {
			owned++
			if strings.EqualFold(n.Name, name) {
				a.mu.Unlock()
				fail(http.StatusConflict, "你已经有一个同名网络，请换一个名称。")
				return
			}
		}
	}
	if owned >= 20 {
		a.mu.Unlock()
		fail(http.StatusBadRequest, "每个用户最多创建 20 个网络。")
		return
	}
	a.mu.Unlock()

	netID, err := a.generateNetworkID()
	if err != nil {
		fail(http.StatusInternalServerError, "生成网络标识失败："+err.Error())
		return
	}
	if err := a.hs.CreateUser(r.Context(), netID); err != nil {
		fail(http.StatusBadGateway, "创建网络后端失败："+err.Error())
		return
	}
	net := &Network{ID: netID, Name: name, OwnerID: user.ID, HSUser: netID, CreatedAt: time.Now()}
	a.mu.Lock()
	a.state.Networks = append(a.state.Networks, net)
	err = a.saveStateLocked()
	a.mu.Unlock()
	if err != nil {
		_ = a.hs.DestroyNetworkUser(context.Background(), netID)
		fail(http.StatusInternalServerError, "保存网络失败："+err.Error())
		return
	}
	log.Printf("audit action=network_create actor=%s network=%s ip=%s result=ok", user.Username, net.ID, a.clientIP(r))
	a.redirectFlash(w, r, "/admin/networks/"+net.ID, "ok", "网络已创建。现在可以生成预授权 Key 或批准待加入设备。")
}

func (a *App) loadNetworkForUser(w http.ResponseWriter, r *http.Request, netID string) (*User, *Network, bool) {
	user := userFromCtx(r)
	if user == nil {
		http.Redirect(w, r, "/admin/login", http.StatusFound)
		return nil, nil, false
	}
	a.mu.Lock()
	net := a.findNetworkLocked(netID)
	var cp *Network
	if net != nil {
		v := *net
		cp = &v
	}
	ok := a.canAccessNetworkLocked(user, net)
	a.mu.Unlock()
	if cp == nil {
		a.renderError(w, r, http.StatusNotFound, "网络不存在。", user)
		return nil, nil, false
	}
	if !ok {
		a.renderError(w, r, http.StatusForbidden, "你没有权限访问该网络。", user)
		return nil, nil, false
	}
	return user, cp, true
}

func (a *App) buildNetworkDetail(r *http.Request, user *User, net *Network) (*networkDetail, error) {
	ctx := r.Context()
	nodes, err := a.hs.ListNodes(ctx, net.HSUser)
	if err != nil {
		return nil, err
	}
	keys, err := a.hs.ListPreAuthKeys(ctx)
	if err != nil {
		return nil, err
	}
	nd := &networkDetail{
		ID:        net.ID,
		Name:      net.Name,
		HSUser:    net.HSUser,
		ServerURL: a.cfg.ServerURL,
		CreatedAt: fmtTime(net.CreatedAt),
		IsAdmin:   user.Role == "admin",
	}
	a.mu.Lock()
	if o := a.findUserByIDLocked(net.OwnerID); o != nil {
		nd.OwnerName = o.Username
	} else {
		nd.OwnerName = "未知用户"
	}
	a.mu.Unlock()

	sort.Slice(nodes, func(i, j int) bool { return nodes[i].ID < nodes[j].ID })
	for _, n := range nodes {
		name := n.GivenName
		if name == "" {
			name = n.Name
		}
		if name == "" {
			name = fmt.Sprintf("device-%d", n.ID)
		}
		seen := map[string]bool{}
		var routes []string
		addRoutes := func(list []string) {
			for _, rt := range list {
				rt = strings.TrimSpace(rt)
				if rt != "" && !seen[rt] {
					seen[rt] = true
					routes = append(routes, rt)
				}
			}
		}
		addRoutes(n.AvailableRoutes)
		addRoutes(n.ApprovedRoutes)
		addRoutes(n.SubnetRoutes)
		approvedSet := map[string]bool{}
		for _, rt := range n.ApprovedRoutes {
			approvedSet[rt] = true
		}
		sort.Strings(routes)
		rvs := make([]routeView, 0, len(routes))
		for _, rt := range routes {
			rvs = append(rvs, routeView{CIDR: rt, Approved: approvedSet[rt], Exit: rt == "0.0.0.0/0" || rt == "::/0"})
		}
		last := "—"
		if t := n.LastSeen.time(); !t.IsZero() {
			last = fmtTime(t)
		}
		nd.Nodes = append(nd.Nodes, nodeView{
			ID:         n.ID,
			Name:       name,
			IPs:        strings.Join(n.IPAddresses, ", "),
			Online:     n.Online,
			LastSeen:   last,
			CreatedAt:  fmtTime(n.CreatedAt.time()),
			MachineKey: n.MachineKey,
			Routes:     rvs,
		})
	}
	nd.CanDelete = len(nd.Nodes) == 0

	now := time.Now()
	var activeKeys, historyKeys []keyView
	for _, k := range keys {
		if k.User == nil || k.User.Name != net.HSUser {
			continue
		}
		typ := "一次性"
		if k.Reusable {
			typ = "可复用"
		}
		if k.Ephemeral {
			typ += " · 临时"
		}
		exp := k.Expiration.time()
		active := preAuthKeyActive(k, now)
		status, class := "有效", "green"
		if !active {
			status, class = "已使用", "gray"
			if !exp.IsZero() && !now.Before(exp) {
				status, class = "已过期", "gray"
			}
		}
		masked := k.Key
		if masked == "" {
			masked = "(无)"
		}
		kv := keyView{
			ID:          k.ID,
			MaskedKey:   masked,
			Type:        typ,
			Status:      status,
			StatusClass: class,
			CreatedAt:   fmtTime(k.CreatedAt.time()),
			ExpiresAt:   fmtTime(exp),
			Active:      active,
		}
		if active {
			activeKeys = append(activeKeys, kv)
		} else {
			historyKeys = append(historyKeys, kv)
		}
	}
	sort.Slice(activeKeys, func(i, j int) bool { return activeKeys[i].ID > activeKeys[j].ID })
	sort.Slice(historyKeys, func(i, j int) bool { return historyKeys[i].ID > historyKeys[j].ID })
	nd.Keys = activeKeys
	nd.HistoryTotal = len(historyKeys)
	if len(historyKeys) > maxHistoryKeys {
		nd.HistoryOlderCount = len(historyKeys) - maxHistoryKeys
		historyKeys = historyKeys[:maxHistoryKeys]
	}
	nd.HistoryKeys = historyKeys
	return nd, nil
}

func (a *App) renderNetworkPage(w http.ResponseWriter, r *http.Request, user *User, net *Network, status int, errMsg string, newKey *keyCreatedView) {
	nd, err := a.buildNetworkDetail(r, user, net)
	if err != nil {
		if errMsg != "" {
			errMsg += "；"
		}
		errMsg += "读取网络数据失败：" + err.Error()
		a.renderError(w, r, http.StatusBadGateway, errMsg, user)
		return
	}
	if newKey != nil {
		d := a.basePage(r, "预授权 Key 已生成")
		d.ActiveNav = "dashboard"
		d.Error = errMsg
		d.Network = nd
		d.NewKey = newKey
		a.render(w, r, http.StatusOK, "key_created", d)
		return
	}
	d := a.basePage(r, net.Name)
	d.ActiveNav = "dashboard"
	d.Error = errMsg
	d.Network = nd
	a.render(w, r, status, "network", d)
}

func (a *App) handleNetworkDetail(w http.ResponseWriter, r *http.Request) {
	user, net, ok := a.loadNetworkForUser(w, r, r.PathValue("id"))
	if !ok {
		return
	}
	a.renderNetworkPage(w, r, user, net, http.StatusOK, "", nil)
}

func (a *App) handleNetworkRename(w http.ResponseWriter, r *http.Request) {
	_ = r.ParseForm()
	user, net, ok := a.loadNetworkForUser(w, r, r.PathValue("id"))
	if !ok {
		return
	}
	name := strings.TrimSpace(r.PostFormValue("name"))
	if n := len([]rune(name)); n < 1 || n > 40 {
		a.renderNetworkPage(w, r, user, net, http.StatusBadRequest, "网络名称需为 1–40 个字符。", nil)
		return
	}
	if strings.ContainsAny(name, "\r\n\t") {
		a.renderNetworkPage(w, r, user, net, http.StatusBadRequest, "网络名称不能包含换行或制表符。", nil)
		return
	}
	a.mu.Lock()
	for _, n := range a.state.Networks {
		if n.ID != net.ID && n.OwnerID == net.OwnerID && strings.EqualFold(n.Name, name) {
			a.mu.Unlock()
			a.renderNetworkPage(w, r, user, net, http.StatusConflict, "同一拥有者下已有同名网络，请换一个名称。", nil)
			return
		}
	}
	target := a.findNetworkLocked(net.ID)
	if target == nil {
		a.mu.Unlock()
		a.renderError(w, r, http.StatusNotFound, "网络不存在。", user)
		return
	}
	target.Name = name
	err := a.saveStateLocked()
	a.mu.Unlock()
	if err != nil {
		a.renderNetworkPage(w, r, user, net, http.StatusInternalServerError, "保存网络名称失败："+err.Error(), nil)
		return
	}
	a.redirectFlash(w, r, "/admin/networks/"+net.ID, "ok", "网络名称已更新。")
}

func (a *App) handleNetworkDelete(w http.ResponseWriter, r *http.Request) {
	user, net, ok := a.loadNetworkForUser(w, r, r.PathValue("id"))
	if !ok {
		return
	}
	if err := a.hs.DestroyNetworkUser(r.Context(), net.HSUser); err != nil {
		a.renderNetworkPage(w, r, user, net, http.StatusConflict, "无法删除网络："+err.Error(), nil)
		return
	}
	a.mu.Lock()
	kept := a.state.Networks[:0]
	for _, n := range a.state.Networks {
		if n.ID != net.ID {
			kept = append(kept, n)
		}
	}
	a.state.Networks = kept
	err := a.saveStateLocked()
	a.mu.Unlock()
	if err != nil {
		a.renderNetworkPage(w, r, user, net, http.StatusInternalServerError, "网络后端已删除，但保存面板状态失败："+err.Error(), nil)
		return
	}
	log.Printf("audit action=network_delete actor=%s network=%s ip=%s result=ok", user.Username, net.ID, a.clientIP(r))
	a.redirectFlash(w, r, "/admin/", "ok", "网络已删除。")
}

func (a *App) handleRouteToggle(w http.ResponseWriter, r *http.Request) {
	_ = r.ParseForm()
	user, net, ok := a.loadNetworkForUser(w, r, r.PathValue("id"))
	if !ok {
		return
	}
	nodeID, err := strconv.ParseUint(strings.TrimSpace(r.PostFormValue("node_id")), 10, 64)
	if err != nil || nodeID == 0 {
		a.renderNetworkPage(w, r, user, net, http.StatusBadRequest, "设备编号无效。", nil)
		return
	}
	route := strings.TrimSpace(r.PostFormValue("route"))
	action := strings.TrimSpace(r.PostFormValue("action"))
	if route == "" || len(route) > 100 {
		a.renderNetworkPage(w, r, user, net, http.StatusBadRequest, "路由格式无效。", nil)
		return
	}
	if action != "approve" && action != "unapprove" {
		a.renderNetworkPage(w, r, user, net, http.StatusBadRequest, "未知的路由操作。", nil)
		return
	}
	if err := a.hs.SetRoute(r.Context(), net.HSUser, nodeID, route, action == "approve"); err != nil {
		a.renderNetworkPage(w, r, user, net, http.StatusBadRequest, "路由操作失败："+err.Error(), nil)
		return
	}
	a.redirectFlash(w, r, "/admin/networks/"+net.ID+"#devices", "ok", "路由已更新。")
}

func (a *App) handleNodeDelete(w http.ResponseWriter, r *http.Request) {
	_ = r.ParseForm()
	user, net, ok := a.loadNetworkForUser(w, r, r.PathValue("id"))
	if !ok {
		return
	}
	nodeID, err := strconv.ParseUint(strings.TrimSpace(r.PostFormValue("node_id")), 10, 64)
	if err != nil || nodeID == 0 {
		a.renderNetworkPage(w, r, user, net, http.StatusBadRequest, "设备编号无效。", nil)
		return
	}
	if err := a.hs.RemoveNode(r.Context(), net.HSUser, nodeID); err != nil {
		a.renderNetworkPage(w, r, user, net, http.StatusBadRequest, "移除设备失败："+err.Error(), nil)
		return
	}
	log.Printf("audit action=node_delete actor=%s network=%s node=%d ip=%s result=ok", user.Username, net.ID, nodeID, a.clientIP(r))
	a.redirectFlash(w, r, "/admin/networks/"+net.ID+"#devices", "ok", "设备已移除。")
}

func (a *App) handleKeyCreate(w http.ResponseWriter, r *http.Request) {
	_ = r.ParseForm()
	user, net, ok := a.loadNetworkForUser(w, r, r.PathValue("id"))
	if !ok {
		return
	}
	expiration := strings.TrimSpace(r.PostFormValue("expiration"))
	switch expiration {
	case "1h", "24h", "7d", "30d":
	default:
		expiration = "24h"
	}
	reusable := r.PostFormValue("reusable") != ""
	ephemeral := r.PostFormValue("ephemeral") != ""

	hsu, err := a.hs.FindUser(r.Context(), net.HSUser)
	if err != nil {
		a.renderNetworkPage(w, r, user, net, http.StatusBadGateway, "找不到网络对应的后端账号："+err.Error(), nil)
		return
	}
	key, err := a.hs.CreatePreAuthKey(r.Context(), hsu.ID, reusable, ephemeral, expiration)
	if err != nil {
		a.renderNetworkPage(w, r, user, net, http.StatusBadGateway, "生成预授权 Key 失败："+err.Error(), nil)
		return
	}
	typ := "一次性"
	if reusable {
		typ = "可复用"
	}
	if ephemeral {
		typ += " · 临时"
	}
	nk := &keyCreatedView{
		NetworkID: net.ID,
		Key:       key.Key,
		Type:      typ,
		ExpiresAt: fmtTime(key.Expiration.time()),
		Command:   fmt.Sprintf("tailscale up --login-server=%s --authkey=%s", a.cfg.ServerURL, key.Key),
	}
	log.Printf("audit action=key_create actor=%s network=%s type=%s ip=%s result=ok", user.Username, net.ID, typ, a.clientIP(r))
	a.renderNetworkPage(w, r, user, net, http.StatusOK, "", nk)
}

func (a *App) handleKeyExpire(w http.ResponseWriter, r *http.Request) {
	_ = r.ParseForm()
	user, net, ok := a.loadNetworkForUser(w, r, r.PathValue("id"))
	if !ok {
		return
	}
	keyID, err := strconv.ParseUint(strings.TrimSpace(r.PostFormValue("key_id")), 10, 64)
	if err != nil || keyID == 0 {
		a.renderNetworkPage(w, r, user, net, http.StatusBadRequest, "预授权 Key 编号无效。", nil)
		return
	}
	if err := a.hs.ExpireKey(r.Context(), net.HSUser, keyID); err != nil {
		a.renderNetworkPage(w, r, user, net, http.StatusBadRequest, "作废预授权 Key 失败："+err.Error(), nil)
		return
	}
	a.redirectFlash(w, r, "/admin/networks/"+net.ID+"#keys", "ok", "预授权 Key 已作废。")
}

func (a *App) handleKeyDelete(w http.ResponseWriter, r *http.Request) {
	_ = r.ParseForm()
	user, net, ok := a.loadNetworkForUser(w, r, r.PathValue("id"))
	if !ok {
		return
	}
	keyID, err := strconv.ParseUint(strings.TrimSpace(r.PostFormValue("key_id")), 10, 64)
	if err != nil || keyID == 0 {
		a.renderNetworkPage(w, r, user, net, http.StatusBadRequest, "预授权 Key 编号无效。", nil)
		return
	}
	if err := a.hs.DeleteKey(r.Context(), net.HSUser, keyID); err != nil {
		a.renderNetworkPage(w, r, user, net, http.StatusBadRequest, "删除预授权 Key 失败："+err.Error(), nil)
		return
	}
	log.Printf("audit action=key_delete actor=%s network=%s key_id=%d ip=%s result=ok", user.Username, net.ID, keyID, a.clientIP(r))
	a.redirectFlash(w, r, "/admin/networks/"+net.ID+"#keys", "ok", "历史预授权 Key 已删除。")
}

func (a *App) handleKeysClearConfirm(w http.ResponseWriter, r *http.Request) {
	user, net, ok := a.loadNetworkForUser(w, r, r.PathValue("id"))
	if !ok {
		return
	}
	nd, err := a.buildNetworkDetail(r, user, net)
	if err != nil {
		a.renderError(w, r, http.StatusBadGateway, "读取网络数据失败："+err.Error(), user)
		return
	}
	if nd.HistoryTotal == 0 {
		a.redirectFlash(w, r, "/admin/networks/"+net.ID+"#keys", "ok", "当前没有可清理的历史 Key。")
		return
	}
	nd.ShowClearConfirm = true
	d := a.basePage(r, net.Name)
	d.ActiveNav = "dashboard"
	d.Network = nd
	a.render(w, r, http.StatusOK, "network", d)
}

func (a *App) handleKeysClear(w http.ResponseWriter, r *http.Request) {
	_ = r.ParseForm()
	user, net, ok := a.loadNetworkForUser(w, r, r.PathValue("id"))
	if !ok {
		return
	}
	deleted, err := a.hs.DeleteInactiveKeys(r.Context(), net.HSUser)
	if err != nil {
		log.Printf("audit action=key_clear actor=%s network=%s deleted=%d ip=%s result=partial_or_error err=%q", user.Username, net.ID, deleted, a.clientIP(r), err.Error())
		if deleted > 0 {
			a.redirectFlash(w, r, "/admin/networks/"+net.ID+"#keys", "error", fmt.Sprintf("已清理 %d 个失效 Key，但后续删除失败：%v", deleted, err))
			return
		}
		a.renderNetworkPage(w, r, user, net, http.StatusBadGateway, "清空历史 Key 失败："+err.Error(), nil)
		return
	}
	if deleted == 0 {
		a.redirectFlash(w, r, "/admin/networks/"+net.ID+"#keys", "ok", "当前没有可清理的历史 Key。")
		return
	}
	log.Printf("audit action=key_clear actor=%s network=%s deleted=%d ip=%s result=ok", user.Username, net.ID, deleted, a.clientIP(r))
	a.redirectFlash(w, r, "/admin/networks/"+net.ID+"#keys", "ok", fmt.Sprintf("已清理 %d 个历史预授权 Key。", deleted))
}

var authIDRe = regexp.MustCompile(`^hskey-authreq-[A-Za-z0-9_-]{24}$`)

func extractAuthID(raw string) string {
	s := strings.TrimSpace(raw)
	if s == "" {
		return ""
	}
	if authIDRe.MatchString(s) {
		return s
	}
	if u, err := url.Parse(s); err == nil && u.Path != "" && (u.Scheme != "" || strings.HasPrefix(s, "/")) {
		base := pathpkg.Base(strings.TrimRight(u.Path, "/"))
		if authIDRe.MatchString(base) {
			return base
		}
	}
	if idx := strings.Index(s, "hskey-authreq-"); idx >= 0 {
		cand := s[idx:]
		need := len("hskey-authreq-") + 24
		if len(cand) >= need {
			cand = cand[:need]
		}
		if authIDRe.MatchString(cand) {
			return cand
		}
	}
	return ""
}

func (a *App) handleAuthAction(w http.ResponseWriter, r *http.Request) {
	_ = r.ParseForm()
	user, net, ok := a.loadNetworkForUser(w, r, r.PathValue("id"))
	if !ok {
		return
	}
	action := strings.TrimSpace(r.PostFormValue("action"))
	authID := extractAuthID(r.PostFormValue("auth_id"))
	if authID == "" {
		a.renderNetworkPage(w, r, user, net, http.StatusBadRequest, "Auth ID 格式不正确。请粘贴完整注册链接，或形如 hskey-authreq-… 的 Auth ID。", nil)
		return
	}
	switch action {
	case "approve":
		if err := a.hs.AuthRegister(r.Context(), authID, net.HSUser); err != nil {
			a.renderNetworkPage(w, r, user, net, http.StatusBadRequest, "批准注册请求失败（可能已过期或已处理）："+err.Error(), nil)
			return
		}
		log.Printf("audit action=device_approve actor=%s network=%s ip=%s result=ok", user.Username, net.ID, a.clientIP(r))
		a.redirectFlash(w, r, "/admin/networks/"+net.ID+"#auth", "ok", "已批准该设备加入本网络。")
	case "reject":
		if err := a.hs.AuthReject(r.Context(), authID); err != nil {
			a.renderNetworkPage(w, r, user, net, http.StatusBadRequest, "拒绝注册请求失败（可能已过期或已处理）："+err.Error(), nil)
			return
		}
		log.Printf("audit action=device_reject actor=%s network=%s ip=%s result=ok", user.Username, net.ID, a.clientIP(r))
		a.redirectFlash(w, r, "/admin/networks/"+net.ID+"#auth", "ok", "已拒绝该注册请求。")
	default:
		a.renderNetworkPage(w, r, user, net, http.StatusBadRequest, "未知操作。", nil)
	}
}

// ---------- admin: users & registration mode ----------

func (a *App) buildUsersPage(r *http.Request, title, errMsg string, newInvite *inviteView) pageData {
	d := a.basePage(r, title)
	d.ActiveNav = "users"
	d.Error = errMsg
	d.NewInvite = newInvite
	now := time.Now()
	a.mu.Lock()
	kept := a.state.Users[:0]
	pruned := false
	for _, u := range a.state.Users {
		if u.Status == "pending" && now.Sub(u.CreatedAt) > pendingTTL {
			pruned = true
			continue
		}
		kept = append(kept, u)
	}
	a.state.Users = kept
	if pruned {
		if err := a.saveStateLocked(); err != nil {
			log.Printf("warn: prune pending users: %v", err)
		}
	}
	all := append([]*User(nil), a.state.Users...)
	sort.SliceStable(all, func(i, j int) bool {
		if all[i].Role != all[j].Role {
			return all[i].Role == "admin"
		}
		return all[i].CreatedAt.After(all[j].CreatedAt)
	})
	var users, pending []userView
	for _, u := range all {
		uv := userView{
			ID:          u.ID,
			Username:    u.Username,
			Role:        u.Role,
			RoleLabel:   roleLabel(u.Role),
			Status:      u.Status,
			StatusLabel: userStatusLabel(u),
			StatusClass: userStatusClass(u),
			Note:        u.Note,
			CreatedAt:   fmtTime(u.CreatedAt),
			SourceIP:    u.SourceIP,
		}
		if u.Status == "invited" && !u.InviteExpires.IsZero() && !now.Before(u.InviteExpires) {
			uv.InviteExpired = true
			uv.InviteExpiredText = "激活码已过期，请重发"
		}
		if u.Status == "pending" {
			pending = append(pending, uv)
		} else {
			users = append(users, uv)
		}
	}
	a.mu.Unlock()
	d.Users = users
	d.Pending = pending
	return d
}

func (a *App) handleUsersGet(w http.ResponseWriter, r *http.Request) {
	a.render(w, r, http.StatusOK, "users", a.buildUsersPage(r, "用户管理", "", nil))
}

func (a *App) handleModePost(w http.ResponseWriter, r *http.Request) {
	_ = r.ParseForm()
	mode := strings.TrimSpace(r.PostFormValue("mode"))
	if mode != registrationClosed && mode != registrationApproval && mode != registrationOpen {
		a.redirectFlash(w, r, "/admin/users", "error", "未知的注册模式。")
		return
	}
	a.mu.Lock()
	a.state.RegistrationMode = mode
	err := a.saveStateLocked()
	a.mu.Unlock()
	if err != nil {
		a.redirectFlash(w, r, "/admin/users", "error", "保存注册模式失败："+err.Error())
		return
	}
	log.Printf("audit action=mode_change actor=%s mode=%s ip=%s result=ok", userFromCtx(r).Username, mode, a.clientIP(r))
	a.redirectFlash(w, r, "/admin/users", "ok", "注册模式已切换为："+modeLabel(mode)+"。")
}

func (a *App) handleUserCreate(w http.ResponseWriter, r *http.Request) {
	_ = r.ParseForm()
	rawUser := r.PostFormValue("username")
	note := strings.TrimSpace(r.PostFormValue("note"))
	username, err := validateUsername(rawUser)
	if err != nil {
		a.render(w, r, http.StatusBadRequest, "users", a.buildUsersPage(r, "用户管理", err.Error(), nil))
		return
	}
	if len([]rune(note)) > 120 {
		a.render(w, r, http.StatusBadRequest, "users", a.buildUsersPage(r, "用户管理", "备注最多 120 个字符。", nil))
		return
	}
	idHex, err := randomHex(6)
	if err != nil {
		a.render(w, r, http.StatusInternalServerError, "users", a.buildUsersPage(r, "用户管理", "生成账号标识失败："+err.Error(), nil))
		return
	}
	now := time.Now()
	code := generateInviteCode()
	expires := now.Add(inviteTTL)
	a.mu.Lock()
	if a.findUserByUsernameLocked(username) != nil {
		a.mu.Unlock()
		a.render(w, r, http.StatusConflict, "users", a.buildUsersPage(r, "用户管理", "该用户名已存在。", nil))
		return
	}
	u := &User{
		ID:            "u-" + idHex,
		Username:      username,
		Role:          "user",
		Status:        "invited",
		Note:          note,
		InviteHash:    inviteHash(code),
		InviteExpires: expires,
		CreatedAt:     now,
		UpdatedAt:     now,
	}
	a.state.Users = append(a.state.Users, u)
	err = a.saveStateLocked()
	a.mu.Unlock()
	if err != nil {
		a.render(w, r, http.StatusInternalServerError, "users", a.buildUsersPage(r, "用户管理", "保存用户失败："+err.Error(), nil))
		return
	}
	log.Printf("audit action=user_create actor=%s target=%s ip=%s result=ok", userFromCtx(r).Username, username, a.clientIP(r))
	inv := &inviteView{Username: username, Code: code, ExpiresAt: fmtTime(expires), ActivatePath: "/admin/activate"}
	a.render(w, r, http.StatusOK, "users", a.buildUsersPage(r, "用户管理", "", inv))
}

func (a *App) handleUserInvite(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	now := time.Now()
	code := generateInviteCode()
	expires := now.Add(inviteTTL)
	a.mu.Lock()
	u := a.findUserByIDLocked(id)
	if u == nil || u.Role != "user" || u.Status != "invited" {
		a.mu.Unlock()
		a.render(w, r, http.StatusBadRequest, "users", a.buildUsersPage(r, "用户管理", "该用户当前不需要激活码。", nil))
		return
	}
	u.InviteHash = inviteHash(code)
	u.InviteExpires = expires
	u.UpdatedAt = now
	err := a.saveStateLocked()
	username := u.Username
	a.mu.Unlock()
	if err != nil {
		a.render(w, r, http.StatusInternalServerError, "users", a.buildUsersPage(r, "用户管理", "保存激活码失败："+err.Error(), nil))
		return
	}
	log.Printf("audit action=user_invite actor=%s target=%s ip=%s result=ok", userFromCtx(r).Username, username, a.clientIP(r))
	inv := &inviteView{Username: username, Code: code, ExpiresAt: fmtTime(expires), ActivatePath: "/admin/activate"}
	a.render(w, r, http.StatusOK, "users", a.buildUsersPage(r, "用户管理", "", inv))
}

func (a *App) handleUserApprove(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	a.mu.Lock()
	u := a.findUserByIDLocked(id)
	if u == nil || u.Status != "pending" {
		a.mu.Unlock()
		a.redirectFlash(w, r, "/admin/users", "error", "该申请不存在或已处理。")
		return
	}
	u.Status = "active"
	u.UpdatedAt = time.Now()
	username := u.Username
	err := a.saveStateLocked()
	a.mu.Unlock()
	if err != nil {
		a.redirectFlash(w, r, "/admin/users", "error", "批准失败："+err.Error())
		return
	}
	log.Printf("audit action=user_approve actor=%s target=%s ip=%s result=ok", userFromCtx(r).Username, username, a.clientIP(r))
	a.redirectFlash(w, r, "/admin/users", "ok", "已批准用户 "+username+"。")
}

func (a *App) handleUserReject(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	a.mu.Lock()
	u := a.findUserByIDLocked(id)
	if u == nil || u.Status != "pending" {
		a.mu.Unlock()
		a.redirectFlash(w, r, "/admin/users", "error", "该申请不存在或已处理。")
		return
	}
	username := u.Username
	kept := a.state.Users[:0]
	for _, x := range a.state.Users {
		if x.ID != id {
			kept = append(kept, x)
		}
	}
	a.state.Users = kept
	err := a.saveStateLocked()
	a.mu.Unlock()
	if err != nil {
		a.redirectFlash(w, r, "/admin/users", "error", "拒绝失败："+err.Error())
		return
	}
	log.Printf("audit action=user_reject actor=%s target=%s ip=%s result=ok", userFromCtx(r).Username, username, a.clientIP(r))
	a.redirectFlash(w, r, "/admin/users", "ok", "已拒绝并移除申请。")
}

func (a *App) handleUserDisable(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	a.mu.Lock()
	u := a.findUserByIDLocked(id)
	if u == nil || u.Role == "admin" || u.Status != "active" {
		a.mu.Unlock()
		a.redirectFlash(w, r, "/admin/users", "error", "该用户当前无法停用。")
		return
	}
	u.Status = "disabled"
	u.UpdatedAt = time.Now()
	username := u.Username
	a.deleteUserSessionsLocked(u.ID)
	err := a.saveStateLocked()
	a.mu.Unlock()
	if err != nil {
		a.redirectFlash(w, r, "/admin/users", "error", "停用失败："+err.Error())
		return
	}
	log.Printf("audit action=user_disable actor=%s target=%s ip=%s result=ok", userFromCtx(r).Username, username, a.clientIP(r))
	a.redirectFlash(w, r, "/admin/users", "ok", "已停用用户 "+username+"，其所有会话已失效。")
}

func (a *App) handleUserEnable(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	a.mu.Lock()
	u := a.findUserByIDLocked(id)
	if u == nil || u.Role == "admin" || u.Status != "disabled" || u.PasswordHash == "" {
		a.mu.Unlock()
		a.redirectFlash(w, r, "/admin/users", "error", "该用户当前无法启用。")
		return
	}
	u.Status = "active"
	u.UpdatedAt = time.Now()
	username := u.Username
	err := a.saveStateLocked()
	a.mu.Unlock()
	if err != nil {
		a.redirectFlash(w, r, "/admin/users", "error", "启用失败："+err.Error())
		return
	}
	log.Printf("audit action=user_enable actor=%s target=%s ip=%s result=ok", userFromCtx(r).Username, username, a.clientIP(r))
	a.redirectFlash(w, r, "/admin/users", "ok", "已启用用户 "+username+"。")
}

// ---------- account ----------

func (a *App) handleAccountGet(w http.ResponseWriter, r *http.Request) {
	d := a.basePage(r, "账号")
	d.ActiveNav = "account"
	a.render(w, r, http.StatusOK, "account", d)
}

func (a *App) handlePasswordChange(w http.ResponseWriter, r *http.Request) {
	_ = r.ParseForm()
	oldpw := r.PostFormValue("old_password")
	newpw := r.PostFormValue("new_password")
	confirm := r.PostFormValue("confirm")
	user := userFromCtx(r)

	d := a.basePage(r, "账号")
	d.ActiveNav = "account"
	fail := func(status int, msg string) {
		d.Error = msg
		a.render(w, r, status, "account", d)
	}
	if newpw != confirm {
		fail(http.StatusBadRequest, "两次输入的新密码不一致。")
		return
	}
	if err := validatePassword(newpw); err != nil {
		fail(http.StatusBadRequest, err.Error())
		return
	}
	a.mu.Lock()
	u := a.findUserByIDLocked(user.ID)
	if u == nil {
		a.mu.Unlock()
		fail(http.StatusNotFound, "账号不存在。")
		return
	}
	if !verifyPassword(u.PasswordHash, oldpw) {
		a.mu.Unlock()
		fail(http.StatusBadRequest, "当前密码不正确。")
		return
	}
	hash, err := hashPassword(newpw)
	if err != nil {
		a.mu.Unlock()
		fail(http.StatusInternalServerError, "生成密码哈希失败："+err.Error())
		return
	}
	u.PasswordHash = hash
	u.UpdatedAt = time.Now()
	a.deleteOtherSessionsLocked(u.ID, sessKeyFromCtx(r))
	err = a.saveStateLocked()
	a.mu.Unlock()
	if err != nil {
		fail(http.StatusInternalServerError, "保存新密码失败："+err.Error())
		return
	}
	log.Printf("audit action=password_change actor=%s ip=%s result=ok", user.Username, a.clientIP(r))
	a.redirectFlash(w, r, "/admin/account", "ok", "密码已更新，其他设备上的会话已全部失效。")
}