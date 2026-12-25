package main

import (
	"context"
	"crypto/rand"
	"crypto/subtle"
	"crypto/tls"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"math/big"
	"mime"
	"net"
	"net/http"
	"net/smtp"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode/utf8"
)

// ============================================================================
// 全站设置（site.json）：站点信息 / 页脚 / 注册开关 / 邮件服务（SMTP）
// ============================================================================

type SMTPSettings struct {
	Host     string `json:"host"`
	Port     int    `json:"port"`
	Security string `json:"security"` // none | starttls | ssl
	Username string `json:"username"`
	Password string `json:"password"`
	FromAddr string `json:"from_addr"`
	FromName string `json:"from_name"`
}

func (m SMTPSettings) Ready() bool {
	return m.Host != "" && m.Port > 0 && m.Port <= 65535 && validEmail(m.FromAddr)
}

type SiteSettings struct {
	SiteName         string       `json:"site_name"`
	ICP              string       `json:"icp"`
	PoliceICP        string       `json:"police_icp"`
	Copyright        string       `json:"copyright"`
	Notice           string       `json:"notice"`
	Contact          string       `json:"contact"`
	RegistrationOpen bool         `json:"registration_open"`
	EmailDomains     []string     `json:"email_domains"`
	SMTP             SMTPSettings `json:"smtp"`
}

func (s SiteSettings) DisplayName() string {
	if strings.TrimSpace(s.SiteName) != "" {
		return strings.TrimSpace(s.SiteName)
	}
	return "Registry Admin"
}

type SiteStore struct {
	path string
	mu   sync.Mutex
	s    SiteSettings
}

func newSiteStore(adminDataDir string) *SiteStore {
	st := &SiteStore{path: filepath.Join(adminDataDir, "site.json")}
	st.s.EmailDomains = []string{}
	st.s.SMTP.Security = "starttls"
	var loaded SiteSettings
	if err := readJSONFile(st.path, &loaded); err == nil {
		if loaded.EmailDomains == nil {
			loaded.EmailDomains = []string{}
		}
		if loaded.SMTP.Security == "" {
			loaded.SMTP.Security = "starttls"
		}
		st.s = loaded
	}
	return st
}

func (s *SiteStore) Get() SiteSettings {
	s.mu.Lock()
	defer s.mu.Unlock()
	c := s.s
	c.EmailDomains = append([]string{}, s.s.EmailDomains...)
	return c
}

func (s *SiteStore) Save(v SiteSettings) error {
	if v.EmailDomains == nil {
		v.EmailDomains = []string{}
	}
	b, _ := json.MarshalIndent(v, "", "  ")
	if err := writeFileAtomic(s.path, b, 0o600); err != nil {
		return err
	}
	s.mu.Lock()
	s.s = v
	s.mu.Unlock()
	return nil
}

// ---------- 邮箱 / 域名校验 ----------

var emailRe = regexp.MustCompile(`^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$`)
var domainRe = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+$`)

func normalizeEmail(s string) string { return strings.ToLower(strings.TrimSpace(s)) }

func validEmail(s string) bool { return len(s) <= 254 && emailRe.MatchString(s) }

func hasControlChar(s string) bool {
	for _, r := range s {
		if r < 0x20 || r == 0x7f {
			return true
		}
	}
	return false
}

// cleanLine 去首尾空白，拒绝换行/控制字符，限制长度（按字符数）
func cleanLine(s string, max int, label string) (string, error) {
	s = strings.TrimSpace(s)
	if hasControlChar(s) {
		return "", fmt.Errorf("%s不能包含换行或控制字符", label)
	}
	if utf8.RuneCountInString(s) > max {
		return "", fmt.Errorf("%s过长（最多 %d 字）", label, max)
	}
	return s, nil
}

func cleanDomains(list []string) ([]string, error) {
	out := []string{}
	seen := map[string]bool{}
	for _, raw := range list {
		for _, part := range strings.FieldsFunc(raw, func(r rune) bool {
			return r == ',' || r == '，' || r == ';' || r == '；' || r == ' ' || r == '\t' || r == '\n' || r == '\r'
		}) {
			d := strings.ToLower(strings.TrimSpace(strings.TrimPrefix(part, "@")))
			if d == "" {
				continue
			}
			if !domainRe.MatchString(d) {
				return nil, fmt.Errorf("邮箱域名不合法：%s（应为 corp.com 这样的格式）", part)
			}
			if !seen[d] {
				seen[d] = true
				out = append(out, d)
			}
		}
	}
	if len(out) > 20 {
		return nil, errors.New("邮箱域名白名单最多 20 个")
	}
	return out, nil
}

func emailDomain(email string) string {
	if i := strings.LastIndex(email, "@"); i >= 0 {
		return email[i+1:]
	}
	return ""
}

// domainAllowed 白名单为空=不限制；允许子域名（corp.com 也放行 mail.corp.com）
func domainAllowed(email string, domains []string) bool {
	if len(domains) == 0 {
		return true
	}
	d := emailDomain(email)
	for _, allow := range domains {
		allow = strings.ToLower(strings.TrimSpace(strings.TrimPrefix(allow, "@")))
		if allow == "" {
			continue
		}
		if d == allow || strings.HasSuffix(d, "."+allow) {
			return true
		}
	}
	return false
}

// detectRegistryVersion 执行 `/bin/registry --version`，取最后一个字段（如 3.1.5）
func detectRegistryVersion(bin string) string {
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	out, err := exec.CommandContext(ctx, bin, "--version").Output()
	if err != nil {
		return ""
	}
	f := strings.Fields(strings.TrimSpace(string(out)))
	if len(f) == 0 {
		return ""
	}
	return f[len(f)-1]
}

// ============================================================================
// 邮箱验证码（内存存储，重启作废）
// ============================================================================

const (
	codeTTL          = 10 * time.Minute
	codeCooldown     = 60 * time.Second
	codeEmailPerHour = 5
	codeIPPerHour    = 20
	codeMaxAttempts  = 5
)

type emailCode struct {
	Code      string
	ExpiresAt time.Time
	Attempts  int
}

type EmailCodeStore struct {
	mu         sync.Mutex
	codes      map[string]*emailCode
	lastSent   map[string]time.Time
	emailSends map[string][]time.Time
	ipSends    map[string][]time.Time
}

func newEmailCodeStore() *EmailCodeStore {
	return &EmailCodeStore{
		codes:      map[string]*emailCode{},
		lastSent:   map[string]time.Time{},
		emailSends: map[string][]time.Time{},
		ipSends:    map[string][]time.Time{},
	}
}

func codeKey(purpose, email string) string { return purpose + "|" + email }

func pruneHour(ts []time.Time, now time.Time) []time.Time {
	out := ts[:0]
	for _, t := range ts {
		if now.Sub(t) < time.Hour {
			out = append(out, t)
		}
	}
	return out
}

func randDigits(n int) string {
	var sb strings.Builder
	for i := 0; i < n; i++ {
		v, _ := rand.Int(rand.Reader, big.NewInt(10))
		sb.WriteByte(byte('0' + v.Int64()))
	}
	return sb.String()
}

// AllowSend 检查冷却（同用途+邮箱 60s）与小时配额（同邮箱 5 封/小时、同 IP 20 封/小时）
func (c *EmailCodeStore) AllowSend(purpose, email, ip string) (bool, int) {
	c.mu.Lock()
	defer c.mu.Unlock()
	now := time.Now()
	if t, ok := c.lastSent[codeKey(purpose, email)]; ok {
		if d := codeCooldown - now.Sub(t); d > 0 {
			return false, int(d.Seconds()) + 1
		}
	}
	es := pruneHour(c.emailSends[email], now)
	c.emailSends[email] = es
	if len(es) >= codeEmailPerHour {
		return false, int(es[0].Add(time.Hour).Sub(now).Seconds()) + 1
	}
	is := pruneHour(c.ipSends[ip], now)
	c.ipSends[ip] = is
	if len(is) >= codeIPPerHour {
		return false, int(is[0].Add(time.Hour).Sub(now).Seconds()) + 1
	}
	return true, 0
}

// Issue 生成并记录验证码（发送失败时调用 Undo 回滚配额与冷却）
func (c *EmailCodeStore) Issue(purpose, email, ip string) string {
	c.mu.Lock()
	defer c.mu.Unlock()
	now := time.Now()
	code := randDigits(6)
	c.codes[codeKey(purpose, email)] = &emailCode{Code: code, ExpiresAt: now.Add(codeTTL)}
	c.lastSent[codeKey(purpose, email)] = now
	c.emailSends[email] = append(pruneHour(c.emailSends[email], now), now)
	c.ipSends[ip] = append(pruneHour(c.ipSends[ip], now), now)
	return code
}

func popLast(ts []time.Time) []time.Time {
	if len(ts) == 0 {
		return ts
	}
	return ts[:len(ts)-1]
}

// Undo 发送失败时撤销刚记录的验证码、冷却与配额
func (c *EmailCodeStore) Undo(purpose, email, ip string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	delete(c.codes, codeKey(purpose, email))
	delete(c.lastSent, codeKey(purpose, email))
	c.emailSends[email] = popLast(c.emailSends[email])
	c.ipSends[ip] = popLast(c.ipSends[ip])
}

// Verify 校验验证码；成功即作废（一次性），错 5 次作废
func (c *EmailCodeStore) Verify(purpose, email, code string) error {
	c.mu.Lock()
	defer c.mu.Unlock()
	k := codeKey(purpose, email)
	ec := c.codes[k]
	if ec == nil {
		return errors.New("验证码无效，请先获取验证码")
	}
	if time.Now().After(ec.ExpiresAt) {
		delete(c.codes, k)
		return errors.New("验证码已过期，请重新获取")
	}
	code = strings.TrimSpace(code)
	if subtle.ConstantTimeCompare([]byte(code), []byte(ec.Code)) != 1 {
		ec.Attempts++
		if ec.Attempts >= codeMaxAttempts {
			delete(c.codes, k)
			return errors.New("验证码错误次数过多，请重新获取")
		}
		return errors.New("验证码不正确")
	}
	delete(c.codes, k)
	return nil
}

// ============================================================================
// SMTP 发信（纯标准库）
// ============================================================================

// plainAuth 自己实现 PLAIN 认证（Go 自带 smtp.PlainAuth 禁止在非 TLS 连接上发密码，
// 这里为内网无加密中继放开限制；是否使用明文由管理员在加密方式里显式选择）
type plainAuth struct{ username, password string }

func (a *plainAuth) Start(server *smtp.ServerInfo) (string, []byte, error) {
	return "PLAIN", []byte("\x00" + a.username + "\x00" + a.password), nil
}
func (a *plainAuth) Next(fromServer []byte, more bool) ([]byte, error) { return nil, nil }

func buildMailMessage(m SMTPSettings, to, subject, body string) string {
	from := m.FromAddr
	if strings.TrimSpace(m.FromName) != "" {
		from = mime.QEncoding.Encode("utf-8", m.FromName) + " <" + m.FromAddr + ">"
	}
	var b strings.Builder
	b.WriteString("From: " + from + "\r\n")
	b.WriteString("To: <" + to + ">\r\n")
	b.WriteString("Subject: " + mime.QEncoding.Encode("utf-8", subject) + "\r\n")
	b.WriteString("Date: " + time.Now().Format(time.RFC1123Z) + "\r\n")
	b.WriteString("MIME-Version: 1.0\r\n")
	b.WriteString("Content-Type: text/plain; charset=UTF-8\r\n")
	b.WriteString("Content-Transfer-Encoding: base64\r\n\r\n")
	enc := base64.StdEncoding.EncodeToString([]byte(body))
	for len(enc) > 76 {
		b.WriteString(enc[:76] + "\r\n")
		enc = enc[76:]
	}
	b.WriteString(enc + "\r\n")
	return b.String()
}

func sendMail(m SMTPSettings, to, subject, body string) error {
	if !m.Ready() {
		return errors.New("邮件服务未配置完整")
	}
	addr := net.JoinHostPort(m.Host, strconv.Itoa(m.Port))
	tlsCfg := &tls.Config{ServerName: m.Host}
	var conn net.Conn
	var err error
	if m.Security == "ssl" {
		d := &net.Dialer{Timeout: 10 * time.Second}
		conn, err = tls.DialWithDialer(d, "tcp", addr, tlsCfg)
	} else {
		conn, err = net.DialTimeout("tcp", addr, 10*time.Second)
	}
	if err != nil {
		return fmt.Errorf("连接 SMTP 服务器失败: %v", err)
	}
	_ = conn.SetDeadline(time.Now().Add(30 * time.Second))
	c, err := smtp.NewClient(conn, m.Host)
	if err != nil {
		conn.Close()
		return fmt.Errorf("SMTP 握手失败: %v", err)
	}
	defer c.Close()
	if err := c.Hello("registry-admin"); err != nil {
		return fmt.Errorf("SMTP EHLO 失败: %v", err)
	}
	if m.Security == "starttls" {
		if ok, _ := c.Extension("STARTTLS"); !ok {
			return errors.New("SMTP 服务器不支持 STARTTLS，可把加密方式改为 ssl 或 none")
		}
		if err := c.StartTLS(tlsCfg); err != nil {
			return fmt.Errorf("STARTTLS 失败: %v", err)
		}
	}
	if m.Username != "" {
		if ok, _ := c.Extension("AUTH"); ok {
			if err := c.Auth(&plainAuth{username: m.Username, password: m.Password}); err != nil {
				return fmt.Errorf("SMTP 认证失败: %v", err)
			}
		} else {
			return errors.New("SMTP 服务器不支持 AUTH 登录（如无需认证请清空用户名）")
		}
	}
	if err := c.Mail(m.FromAddr); err != nil {
		return fmt.Errorf("MAIL FROM 被拒绝: %v", err)
	}
	if err := c.Rcpt(to); err != nil {
		return fmt.Errorf("收件人被拒绝: %v", err)
	}
	w, err := c.Data()
	if err != nil {
		return fmt.Errorf("DATA 失败: %v", err)
	}
	if _, err := w.Write([]byte(buildMailMessage(m, to, subject, body))); err != nil {
		return err
	}
	if err := w.Close(); err != nil {
		return fmt.Errorf("邮件发送失败: %v", err)
	}
	_ = c.Quit()
	return nil
}

// mailText 返回验证码/测试邮件的标题与正文
func (a *App) mailText(s SiteSettings, kind, code string) (subject, body string) {
	name := s.DisplayName()
	url := a.cfg.PublicBaseURL
	switch kind {
	case "register":
		subject = fmt.Sprintf("【%s】注册验证码", name)
		body = fmt.Sprintf("你正在注册 %s（%s）的账号。\n\n验证码：%s\n\n验证码 10 分钟内有效，只能使用一次。\n如果这不是你本人操作，请忽略这封邮件。\n", name, url, code)
	case "reset":
		subject = fmt.Sprintf("【%s】重置密码验证码", name)
		body = fmt.Sprintf("你正在找回 %s（%s）账号的密码。\n\n验证码：%s\n\n验证码 10 分钟内有效，只能使用一次；验证通过后可以设置新密码。\n重置成功后，该账号的所有登录会话和 API 令牌都会失效。\n如果这不是你本人操作，请忽略这封邮件，你的密码不会被修改。\n", name, url, code)
	case "bind":
		subject = fmt.Sprintf("【%s】邮箱绑定验证码", name)
		body = fmt.Sprintf("你正在给 %s（%s）的账号绑定这个邮箱。\n\n验证码：%s\n\n验证码 10 分钟内有效，只能使用一次。\n如果这不是你本人操作，请忽略这封邮件。\n", name, url, code)
	default: // test
		subject = fmt.Sprintf("【%s】SMTP 测试邮件", name)
		body = fmt.Sprintf("这是一封来自 %s（%s）的测试邮件，说明邮件服务配置可用。\n发送时间：%s\n", name, url, time.Now().Format("2006-01-02 15:04:05"))
	}
	return
}

func rateLimited(w http.ResponseWriter, retry int) {
	if retry < 1 {
		retry = 1
	}
	w.Header().Set("Retry-After", strconv.Itoa(retry))
	errJSON(w, http.StatusTooManyRequests, "rate_limited", fmt.Sprintf("操作过于频繁，请 %d 秒后再试", retry), map[string]any{"retry_after_sec": retry})
}

// ============================================================================
// 全站设置 / 页脚数据 handler
// ============================================================================

// handleSitePublic GET /api/v1/site（免登录）：页脚与注册页所需公开数据；admin 登录后多返回磁盘/GC 信息
func (a *App) handleSitePublic(w http.ResponseWriter, r *http.Request) {
	s := a.site.Get()
	free, total := diskStats(a.cfg.StorageDir)
	freeMB := int64(free / 1048576)
	regOK := a.registryAlive()
	gc := a.gc.Status()
	status := "ok"
	if !regOK || freeMB < a.cfg.MinFreeMB {
		status = "degraded"
	} else if gc.State == "running" {
		status = "gc"
	}
	pubProjects := 0
	for _, n := range a.projects.ListNames() {
		pp, _, _ := a.projectPublic(n)
		if pp.Published {
			pubProjects++
		}
	}
	repos, tags := 0, 0
	var storage int64
	if regOK {
		if idx, err := a.idx.Get(); err == nil {
			repos = len(idx.Repos)
			tags = idx.TotalTags
			storage = a.gc.StorageBytes()
		}
	}
	domains := s.EmailDomains
	if domains == nil {
		domains = []string{}
	}
	data := map[string]any{
		"site_name":         s.SiteName,
		"icp":               s.ICP,
		"police_icp":        s.PoliceICP,
		"copyright":         s.Copyright,
		"notice":            s.Notice,
		"contact":           s.Contact,
		"registration_open": s.RegistrationOpen,
		"email_domains":     domains,
		"smtp_ready":        s.SMTP.Ready(),
		"build":             map[string]string{"version": buildVersion, "commit": buildCommit, "time": buildTime},
		"registry_version":  a.registryVersion,
		"registry_addr":     a.cfg.RegistryPublicAddr,
		"stats":             map[string]any{"projects": pubProjects, "repos": repos, "tags": tags, "storage_bytes": storage},
		"status":            status,
	}
	if actx, ok := a.authCtx(r); ok && actx.User.Role == "admin" {
		data["admin"] = map[string]any{
			"disk_free_bytes":  free,
			"disk_total_bytes": total,
			"min_free_mb":      a.cfg.MinFreeMB,
			"uptime_seconds":   int64(time.Since(a.started).Seconds()),
			"gc": map[string]any{
				"state":       gc.State,
				"finished_at": gc.FinishedAt,
				"freed_bytes": gc.FreedBytes,
			},
		}
	}
	okJSON(w, http.StatusOK, data)
}

func (a *App) siteAdminView(s SiteSettings) map[string]any {
	domains := s.EmailDomains
	if domains == nil {
		domains = []string{}
	}
	return map[string]any{
		"site_name":         s.SiteName,
		"icp":               s.ICP,
		"police_icp":        s.PoliceICP,
		"copyright":         s.Copyright,
		"notice":            s.Notice,
		"contact":           s.Contact,
		"registration_open": s.RegistrationOpen,
		"email_domains":     domains,
		"smtp_ready":        s.SMTP.Ready(),
		"smtp": map[string]any{
			"host": s.SMTP.Host, "port": s.SMTP.Port, "security": s.SMTP.Security,
			"username": s.SMTP.Username, "from_addr": s.SMTP.FromAddr, "from_name": s.SMTP.FromName,
			"password_set": s.SMTP.Password != "", "password": "",
		},
		"build":            map[string]string{"version": buildVersion, "commit": buildCommit, "time": buildTime},
		"registry_version": a.registryVersion,
	}
}

func siteDiffDetail(old, next SiteSettings) string {
	var parts []string
	add := func(k string, changed bool) {
		if changed {
			parts = append(parts, k)
		}
	}
	add("site_name", old.SiteName != next.SiteName)
	add("icp", old.ICP != next.ICP)
	add("police_icp", old.PoliceICP != next.PoliceICP)
	add("copyright", old.Copyright != next.Copyright)
	add("notice", old.Notice != next.Notice)
	add("contact", old.Contact != next.Contact)
	add("registration_open", old.RegistrationOpen != next.RegistrationOpen)
	add("email_domains", strings.Join(old.EmailDomains, ",") != strings.Join(next.EmailDomains, ","))
	add("smtp.host", old.SMTP.Host != next.SMTP.Host)
	add("smtp.port", old.SMTP.Port != next.SMTP.Port)
	add("smtp.security", old.SMTP.Security != next.SMTP.Security)
	add("smtp.username", old.SMTP.Username != next.SMTP.Username)
	add("smtp.password", old.SMTP.Password != next.SMTP.Password)
	add("smtp.from_addr", old.SMTP.FromAddr != next.SMTP.FromAddr)
	add("smtp.from_name", old.SMTP.FromName != next.SMTP.FromName)
	if len(parts) == 0 {
		return "(无变化)"
	}
	return strings.Join(parts, ", ")
}

// handleSiteAdmin GET/PUT /api/v1/site/admin（admin）
func (a *App) handleSiteAdmin(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	switch r.Method {
	case http.MethodGet:
		okJSON(w, http.StatusOK, a.siteAdminView(a.site.Get()))
	case http.MethodPut:
		var req struct {
			SiteName         string   `json:"site_name"`
			ICP              string   `json:"icp"`
			PoliceICP        string   `json:"police_icp"`
			Copyright        string   `json:"copyright"`
			Notice           string   `json:"notice"`
			Contact          string   `json:"contact"`
			RegistrationOpen bool     `json:"registration_open"`
			EmailDomains     []string `json:"email_domains"`
			SMTP             struct {
				Host     string `json:"host"`
				Port     int    `json:"port"`
				Security string `json:"security"`
				Username string `json:"username"`
				Password string `json:"password"`
				FromAddr string `json:"from_addr"`
				FromName string `json:"from_name"`
			} `json:"smtp"`
		}
		if err := decodeJSONBody(r, &req); err != nil {
			errJSON(w, http.StatusBadRequest, "bad_request", "JSON 解析失败", nil)
			return
		}
		old := a.site.Get()
		next := old
		var err error
		if next.SiteName, err = cleanLine(req.SiteName, 40, "站点名称"); err != nil {
			errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
			return
		}
		if next.ICP, err = cleanLine(req.ICP, 64, "工信部备案号"); err != nil {
			errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
			return
		}
		if next.PoliceICP, err = cleanLine(req.PoliceICP, 64, "公安备案号"); err != nil {
			errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
			return
		}
		if next.Copyright, err = cleanLine(req.Copyright, 120, "版权/主办单位"); err != nil {
			errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
			return
		}
		if next.Notice, err = cleanLine(req.Notice, 200, "合规提示"); err != nil {
			errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
			return
		}
		if next.Contact, err = cleanLine(req.Contact, 120, "反馈方式"); err != nil {
			errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
			return
		}
		if next.EmailDomains, err = cleanDomains(req.EmailDomains); err != nil {
			errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
			return
		}
		next.RegistrationOpen = req.RegistrationOpen

		// SMTP
		sm := SMTPSettings{}
		if sm.Host, err = cleanLine(req.SMTP.Host, 255, "SMTP 主机"); err != nil {
			errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
			return
		}
		if sm.Username, err = cleanLine(req.SMTP.Username, 128, "SMTP 用户名"); err != nil {
			errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
			return
		}
		if sm.FromName, err = cleanLine(req.SMTP.FromName, 60, "发件人名称"); err != nil {
			errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
			return
		}
		fromAddr := normalizeEmail(req.SMTP.FromAddr)
		if fromAddr != "" && !validEmail(fromAddr) {
			errJSON(w, http.StatusBadRequest, "bad_request", "发件人地址格式不正确（如 noreply@example.com）", nil)
			return
		}
		sm.FromAddr = fromAddr
		sec := strings.ToLower(strings.TrimSpace(req.SMTP.Security))
		if sec == "" {
			sec = "starttls"
		}
		if sec != "none" && sec != "starttls" && sec != "ssl" {
			errJSON(w, http.StatusBadRequest, "bad_request", "加密方式只能是 none / starttls / ssl", nil)
			return
		}
		sm.Security = sec
		port := req.SMTP.Port
		if port == 0 {
			switch sec {
			case "ssl":
				port = 465
			case "starttls":
				port = 587
			default:
				port = 25
			}
		}
		if port < 1 || port > 65535 {
			errJSON(w, http.StatusBadRequest, "bad_request", "SMTP 端口需在 1~65535 之间", nil)
			return
		}
		sm.Port = port
		if len(req.SMTP.Password) > 256 || hasControlChar(req.SMTP.Password) {
			errJSON(w, http.StatusBadRequest, "bad_request", "SMTP 密码过长或包含非法字符", nil)
			return
		}
		if req.SMTP.Password != "" {
			sm.Password = req.SMTP.Password
		} else {
			sm.Password = old.SMTP.Password // 留空 = 保持不变
		}
		next.SMTP = sm
		if next.RegistrationOpen && !next.SMTP.Ready() {
			errJSON(w, http.StatusBadRequest, "bad_request", "开启开放注册前，请先完整填写邮件服务（SMTP 主机、端口、发件人地址）", nil)
			return
		}
		if err := a.site.Save(next); err != nil {
			errJSON(w, http.StatusInternalServerError, "internal", "保存设置失败: "+err.Error(), nil)
			return
		}
		a.audit(ctx, r, "site_update", "ok", siteDiffDetail(old, next))
		okJSON(w, http.StatusOK, a.siteAdminView(a.site.Get()))
	default:
		errJSON(w, http.StatusMethodNotAllowed, "bad_request", "method not allowed", nil)
	}
}

// handleSiteTestMail POST /api/v1/site/test-mail（admin）：用已保存的 SMTP 配置发一封测试邮件
func (a *App) handleSiteTestMail(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	var req struct {
		To string `json:"to"`
	}
	if err := decodeJSONBody(r, &req); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", "JSON 解析失败", nil)
		return
	}
	to := normalizeEmail(req.To)
	if !validEmail(to) {
		errJSON(w, http.StatusBadRequest, "bad_request", "收件人邮箱格式不正确", nil)
		return
	}
	s := a.site.Get()
	if !s.SMTP.Ready() {
		errJSON(w, http.StatusBadRequest, "bad_request", "邮件服务未配置完整（至少需要 SMTP 主机、端口、发件人地址）；请先保存设置再测试", nil)
		return
	}
	subject, body := a.mailText(s, "test", "")
	if err := sendMail(s.SMTP, to, subject, body); err != nil {
		log.Printf("[mail] test to %s: %v", to, err)
		a.audit(ctx, r, "smtp_test", "fail", err.Error())
		errJSON(w, http.StatusBadGateway, "mail_send_failed", "测试邮件发送失败："+err.Error(), nil)
		return
	}
	a.audit(ctx, r, "smtp_test", "ok", to)
	okJSON(w, http.StatusOK, map[string]any{"sent": true, "to": to})
}

// ============================================================================
// 注册 / 邮箱找回 / 邮箱绑定
// ============================================================================

// handleRegisterSendCode POST /api/v1/auth/register/send-code（匿名，仅开放注册时）
func (a *App) handleRegisterSendCode(w http.ResponseWriter, r *http.Request) {
	s := a.site.Get()
	if !s.RegistrationOpen {
		errJSON(w, http.StatusForbidden, "forbidden", "当前未开放注册，请联系管理员", nil)
		return
	}
	var req struct {
		Email string `json:"email"`
	}
	if err := decodeJSONBody(r, &req); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", "JSON 解析失败", nil)
		return
	}
	email := normalizeEmail(req.Email)
	if !validEmail(email) {
		errJSON(w, http.StatusBadRequest, "bad_request", "邮箱格式不正确", nil)
		return
	}
	if !domainAllowed(email, s.EmailDomains) {
		errJSON(w, http.StatusBadRequest, "bad_request", "该邮箱域名不在允许注册的范围内（允许："+strings.Join(s.EmailDomains, "、")+"）", nil)
		return
	}
	if a.auth.findUserByEmail(email) != nil {
		errJSON(w, http.StatusBadRequest, "email_taken", "该邮箱已被注册，可直接登录或使用找回密码", nil)
		return
	}
	if !s.SMTP.Ready() {
		errJSON(w, http.StatusServiceUnavailable, "mail_unavailable", "管理员尚未配置好邮件服务，暂时无法注册", nil)
		return
	}
	ip := clientIP(r)
	if ok, retry := a.codes.AllowSend("register", email, ip); !ok {
		rateLimited(w, retry)
		return
	}
	code := a.codes.Issue("register", email, ip)
	subject, body := a.mailText(s, "register", code)
	if err := sendMail(s.SMTP, email, subject, body); err != nil {
		a.codes.Undo("register", email, ip)
		log.Printf("[mail] register code to %s: %v", email, err)
		a.auth.Audit(AuditEntry{ActorType: "anonymous", ActorID: "-", IP: ip, Action: "email_code", Result: "fail", Detail: "register " + email})
		errJSON(w, http.StatusBadGateway, "mail_send_failed", "验证码邮件发送失败，请稍后重试或联系管理员", nil)
		return
	}
	a.auth.Audit(AuditEntry{ActorType: "anonymous", ActorID: "-", IP: ip, Action: "email_code", Result: "ok", Detail: "register " + email})
	okJSON(w, http.StatusOK, map[string]any{"sent": true, "expires_in": int(codeTTL.Seconds()), "cooldown": int(codeCooldown.Seconds())})
}

// handleRegister POST /api/v1/auth/register（匿名，仅开放注册时）：校验验证码 → 创建普通用户并自动登录
func (a *App) handleRegister(w http.ResponseWriter, r *http.Request) {
	s := a.site.Get()
	if !s.RegistrationOpen {
		errJSON(w, http.StatusForbidden, "forbidden", "当前未开放注册，请联系管理员", nil)
		return
	}
	var req struct {
		Username string `json:"username"`
		Email    string `json:"email"`
		Code     string `json:"code"`
		Password string `json:"password"`
	}
	if err := decodeJSONBody(r, &req); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", "JSON 解析失败", nil)
		return
	}
	username := strings.ToLower(strings.TrimSpace(req.Username))
	if username == "admin" || username == "anonymous" || !usernameRe.MatchString(username) {
		errJSON(w, http.StatusBadRequest, "bad_request", "用户名需以小写字母开头，只含小写字母/数字/_/-，长度 2~32", nil)
		return
	}
	if err := checkPasswordPolicy(req.Password); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
		return
	}
	email := normalizeEmail(req.Email)
	if !validEmail(email) {
		errJSON(w, http.StatusBadRequest, "bad_request", "邮箱格式不正确", nil)
		return
	}
	if !domainAllowed(email, s.EmailDomains) {
		errJSON(w, http.StatusBadRequest, "bad_request", "该邮箱域名不在允许注册的范围内（允许："+strings.Join(s.EmailDomains, "、")+"）", nil)
		return
	}
	ip := clientIP(r)
	if allowed, retry := a.auth.RateCheck("register:" + ip); !allowed {
		rateLimited(w, retry)
		return
	}
	if a.auth.findUser(username) != nil {
		errJSON(w, http.StatusConflict, "conflict", "用户名已被占用，换一个试试", nil)
		return
	}
	if a.auth.findUserByEmail(email) != nil {
		errJSON(w, http.StatusBadRequest, "email_taken", "该邮箱已被注册，可直接登录或使用找回密码", nil)
		return
	}
	if err := a.codes.Verify("register", email, req.Code); err != nil {
		a.auth.RateFail("register:" + ip)
		errJSON(w, http.StatusBadRequest, "invalid_code", err.Error(), nil)
		return
	}
	u, err := a.auth.registerUser(username, req.Password, email)
	if err != nil {
		code := http.StatusConflict
		errCode := "conflict"
		msg := err.Error()
		if errors.Is(err, errEmailTaken) {
			code = http.StatusBadRequest
			errCode = "email_taken"
			msg = "该邮箱已被注册，可直接登录或使用找回密码"
		}
		errJSON(w, code, errCode, msg, nil)
		return
	}
	a.auth.RateSuccess("register:" + ip)
	val := a.auth.createSession(u.Username)
	setSessionCookie(w, val)
	a.auth.Audit(AuditEntry{ActorType: "human", ActorID: u.Username, IP: ip, Action: "register", Result: "ok", Detail: email})
	okJSON(w, http.StatusCreated, map[string]any{"user": map[string]any{"username": u.Username, "role": u.Role, "email": u.Email, "email_verified": true}})
}

// handleForgotSendCode POST /api/v1/auth/forgot-password/send-code（匿名）
// 不管邮箱是否绑定账号，都返回同一句话（防枚举）；只有存在的普通用户才会真的收到邮件。
func (a *App) handleForgotSendCode(w http.ResponseWriter, r *http.Request) {
	s := a.site.Get()
	var req struct {
		Email string `json:"email"`
	}
	if err := decodeJSONBody(r, &req); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", "JSON 解析失败", nil)
		return
	}
	email := normalizeEmail(req.Email)
	if !validEmail(email) {
		errJSON(w, http.StatusBadRequest, "bad_request", "邮箱格式不正确", nil)
		return
	}
	if !s.SMTP.Ready() {
		errJSON(w, http.StatusServiceUnavailable, "mail_unavailable", "管理员尚未配置邮件服务，暂时无法通过邮箱找回密码", nil)
		return
	}
	ip := clientIP(r)
	if ok, retry := a.codes.AllowSend("reset", email, ip); !ok {
		rateLimited(w, retry)
		return
	}
	generic := map[string]any{"sent": true, "message": "如果该邮箱已绑定账号，验证码已发送，10 分钟内有效"}
	u := a.auth.findUserByEmail(email)
	if u == nil || u.Username == "admin" || u.Disabled {
		// 占位：不真发信，但同样消耗配额，避免靠限速/冷却差异枚举邮箱
		a.codes.Issue("reset", email, ip)
		okJSON(w, http.StatusOK, generic)
		return
	}
	code := a.codes.Issue("reset", email, ip)
	subject, body := a.mailText(s, "reset", code)
	if err := sendMail(s.SMTP, email, subject, body); err != nil {
		a.codes.Undo("reset", email, ip)
		log.Printf("[mail] reset code to %s: %v", email, err)
		a.auth.Audit(AuditEntry{ActorType: "anonymous", ActorID: "-", IP: ip, Action: "email_code", Result: "fail", Detail: "reset " + email})
		errJSON(w, http.StatusBadGateway, "mail_send_failed", "验证码邮件发送失败，请稍后重试或联系管理员", nil)
		return
	}
	a.auth.Audit(AuditEntry{ActorType: "anonymous", ActorID: "-", IP: ip, Action: "email_code", Result: "ok", Detail: "reset " + email})
	okJSON(w, http.StatusOK, generic)
}

// handleForgotReset POST /api/v1/auth/forgot-password/reset（匿名）：验证码 + 新密码 → 重置
func (a *App) handleForgotReset(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Email       string `json:"email"`
		Code        string `json:"code"`
		NewPassword string `json:"new_password"`
	}
	if err := decodeJSONBody(r, &req); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", "JSON 解析失败", nil)
		return
	}
	email := normalizeEmail(req.Email)
	if !validEmail(email) {
		errJSON(w, http.StatusBadRequest, "bad_request", "邮箱格式不正确", nil)
		return
	}
	if err := checkPasswordPolicy(req.NewPassword); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
		return
	}
	ip := clientIP(r)
	if allowed, retry := a.auth.RateCheck("reset:" + ip); !allowed {
		rateLimited(w, retry)
		return
	}
	if err := a.codes.Verify("reset", email, req.Code); err != nil {
		a.auth.RateFail("reset:" + ip)
		errJSON(w, http.StatusBadRequest, "invalid_code", err.Error(), nil)
		return
	}
	username, err := a.auth.resetPasswordByEmail(email, req.NewPassword)
	if err != nil {
		if errors.Is(err, errNotFound) {
			errJSON(w, http.StatusBadRequest, "invalid_code", "验证码无效或账号不可用（可能已被禁用），请重新获取验证码", nil)
			return
		}
		errJSON(w, http.StatusInternalServerError, "internal", err.Error(), nil)
		return
	}
	a.auth.RateSuccess("reset:" + ip)
	a.auth.Audit(AuditEntry{ActorType: "recovery", ActorID: username, IP: ip, Action: "password_reset_email", Result: "ok", Detail: email})
	okJSON(w, http.StatusOK, map[string]any{"reset": true, "message": "密码已重置，请用新密码登录"})
}

// handleMeEmailSendCode POST /api/v1/me/email/send-code（登录用户）：给新邮箱发绑定验证码
func (a *App) handleMeEmailSendCode(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	var req struct {
		Email string `json:"email"`
	}
	if err := decodeJSONBody(r, &req); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", "JSON 解析失败", nil)
		return
	}
	email := normalizeEmail(req.Email)
	if !validEmail(email) {
		errJSON(w, http.StatusBadRequest, "bad_request", "邮箱格式不正确", nil)
		return
	}
	if email == strings.ToLower(ctx.User.Email) {
		errJSON(w, http.StatusBadRequest, "bad_request", "新邮箱与当前邮箱相同", nil)
		return
	}
	if u := a.auth.findUserByEmail(email); u != nil && u.Username != ctx.User.Username {
		errJSON(w, http.StatusBadRequest, "email_taken", "该邮箱已被其他账号使用", nil)
		return
	}
	s := a.site.Get()
	if !s.SMTP.Ready() {
		errJSON(w, http.StatusServiceUnavailable, "mail_unavailable", "管理员尚未配置邮件服务，无法绑定邮箱", nil)
		return
	}
	ip := clientIP(r)
	if ok, retry := a.codes.AllowSend("bind", email, ip); !ok {
		rateLimited(w, retry)
		return
	}
	code := a.codes.Issue("bind", email, ip)
	subject, body := a.mailText(s, "bind", code)
	if err := sendMail(s.SMTP, email, subject, body); err != nil {
		a.codes.Undo("bind", email, ip)
		log.Printf("[mail] bind code to %s: %v", email, err)
		a.audit(ctx, r, "email_code", "fail", "bind "+email)
		errJSON(w, http.StatusBadGateway, "mail_send_failed", "验证码邮件发送失败，请稍后重试", nil)
		return
	}
	a.audit(ctx, r, "email_code", "ok", "bind "+email)
	okJSON(w, http.StatusOK, map[string]any{"sent": true, "expires_in": int(codeTTL.Seconds()), "cooldown": int(codeCooldown.Seconds())})
}

// handleMeEmailBind POST /api/v1/me/email（登录用户）：验证码确认绑定/修改邮箱
func (a *App) handleMeEmailBind(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	var req struct {
		Email string `json:"email"`
		Code  string `json:"code"`
	}
	if err := decodeJSONBody(r, &req); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", "JSON 解析失败", nil)
		return
	}
	email := normalizeEmail(req.Email)
	if !validEmail(email) {
		errJSON(w, http.StatusBadRequest, "bad_request", "邮箱格式不正确", nil)
		return
	}
	if err := a.codes.Verify("bind", email, req.Code); err != nil {
		errJSON(w, http.StatusBadRequest, "invalid_code", err.Error(), nil)
		return
	}
	if err := a.auth.setUserEmail(ctx.User.Username, email, true); err != nil {
		if errors.Is(err, errEmailTaken) {
			errJSON(w, http.StatusBadRequest, "email_taken", "该邮箱已被其他账号使用", nil)
			return
		}
		if errors.Is(err, errNotFound) {
			errJSON(w, http.StatusNotFound, "not_found", "用户不存在", nil)
			return
		}
		errJSON(w, http.StatusInternalServerError, "internal", err.Error(), nil)
		return
	}
	a.audit(ctx, r, "email_bind", "ok", ctx.User.Username+" "+email)
	okJSON(w, http.StatusOK, map[string]any{"email": email, "email_verified": true})
}

// handleUserEmailSet POST /api/v1/users/{u}/email（admin）：直接代设/清空某用户邮箱（无需验证码）
func (a *App) handleUserEmailSet(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	name := r.PathValue("u")
	var req struct {
		Email string `json:"email"`
	}
	if err := decodeJSONBody(r, &req); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", "JSON 解析失败", nil)
		return
	}
	email := normalizeEmail(req.Email)
	if email != "" && !validEmail(email) {
		errJSON(w, http.StatusBadRequest, "bad_request", "邮箱格式不正确", nil)
		return
	}
	if err := a.auth.setUserEmail(name, email, true); err != nil {
		if errors.Is(err, errNotFound) {
			errJSON(w, http.StatusNotFound, "not_found", "用户不存在", nil)
			return
		}
		if errors.Is(err, errEmailTaken) {
			errJSON(w, http.StatusBadRequest, "email_taken", "该邮箱已被其他用户使用", nil)
			return
		}
		errJSON(w, http.StatusInternalServerError, "internal", err.Error(), nil)
		return
	}
	detail := name + " (清空)"
	if email != "" {
		detail = name + " " + email
	}
	a.audit(ctx, r, "user_email_set", "ok", detail)
	okJSON(w, http.StatusOK, map[string]any{"updated": true, "email": email})
}