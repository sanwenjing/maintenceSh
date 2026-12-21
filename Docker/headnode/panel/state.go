package main

import (
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"time"
)

const (
	sessionCookieName    = "headnode_session"
	sessionTTL           = 12 * time.Hour
	recoveryTTL          = 5 * time.Minute
	pendingTTL           = 7 * 24 * time.Hour
	inviteTTL            = 24 * time.Hour
	registrationClosed   = "closed"
	registrationApproval = "approval"
	registrationOpen     = "open"
	pbkdf2Iterations     = 200000
)

var usernameRe = regexp.MustCompile(`^[a-z0-9][a-z0-9_-]{2,23}$`)

// User is a panel account. The root admin has ID/Username "admin" and Role "admin".
type User struct {
	ID            string    `json:"id"`
	Username      string    `json:"username"`
	Role          string    `json:"role"`
	Status        string    `json:"status"` // active, pending, invited, disabled
	PasswordHash  string    `json:"password_hash,omitempty"`
	Note          string    `json:"note,omitempty"`
	SourceIP      string    `json:"source_ip,omitempty"`
	InviteHash    string    `json:"invite_hash,omitempty"`
	InviteExpires time.Time `json:"invite_expires,omitempty"`
	CreatedAt     time.Time `json:"created_at"`
	UpdatedAt     time.Time `json:"updated_at"`
}

// Network is one isolated Tailscale namespace backed by one Headscale user.
type Network struct {
	ID        string    `json:"id"` // also the immutable Headscale user name
	Name      string    `json:"name"`
	OwnerID   string    `json:"owner_id"`
	HSUser    string    `json:"hs_user"`
	CreatedAt time.Time `json:"created_at"`
}

// Session stores only the sha256 of the cookie value, never the cookie itself.
type Session struct {
	UserID    string    `json:"user_id"`
	CreatedAt time.Time `json:"created_at"`
	ExpiresAt time.Time `json:"expires_at"`
}

// State is the whole persisted panel state (JSON file, 0600, atomic rename).
type State struct {
	Version          int                `json:"version"`
	Users            []*User            `json:"users"`
	Networks         []*Network         `json:"networks"`
	Sessions         map[string]Session `json:"sessions"`
	RegistrationMode string             `json:"registration_mode"`
}

func loadState(dataDir string) (*State, error) {
	path := filepath.Join(dataDir, "admin", "state.json")
	b, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return &State{
			Version:          1,
			Users:            []*User{},
			Networks:         []*Network{},
			Sessions:         map[string]Session{},
			RegistrationMode: registrationApproval,
		}, nil
	}
	if err != nil {
		return nil, err
	}
	var s State
	if err := json.Unmarshal(b, &s); err != nil {
		return nil, fmt.Errorf("parse state: %w", err)
	}
	if s.Version == 0 {
		s.Version = 1
	}
	if s.Sessions == nil {
		s.Sessions = map[string]Session{}
	}
	switch s.RegistrationMode {
	case registrationClosed, registrationApproval, registrationOpen:
	default:
		s.RegistrationMode = registrationApproval
	}
	return &s, nil
}

func (a *App) statePath() string {
	return filepath.Join(a.cfg.DataDir, "admin", "state.json")
}

// saveStateLocked writes state atomically. Caller must hold a.mu.
func (a *App) saveStateLocked() error {
	b, err := json.MarshalIndent(a.state, "", "  ")
	if err != nil {
		return err
	}
	dir := filepath.Dir(a.statePath())
	if err := os.MkdirAll(dir, 0700); err != nil {
		return err
	}
	tmp, err := os.CreateTemp(dir, ".state-*.tmp")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	cleanup := func() { _ = os.Remove(tmpName) }
	if err := tmp.Chmod(0600); err != nil {
		_ = tmp.Close()
		cleanup()
		return err
	}
	if _, err := tmp.Write(b); err != nil {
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
	if err := os.Rename(tmpName, a.statePath()); err != nil {
		cleanup()
		return err
	}
	return nil
}

func (a *App) findAdminLocked() *User {
	for _, u := range a.state.Users {
		if u.Role == "admin" {
			return u
		}
	}
	return nil
}

func (a *App) adminExistsLocked() bool {
	return a.findAdminLocked() != nil
}

func (a *App) findUserByUsernameLocked(username string) *User {
	username = strings.ToLower(strings.TrimSpace(username))
	for _, u := range a.state.Users {
		if strings.ToLower(u.Username) == username {
			return u
		}
	}
	return nil
}

func (a *App) findUserByIDLocked(id string) *User {
	for _, u := range a.state.Users {
		if u.ID == id {
			return u
		}
	}
	return nil
}

func copyUser(u *User) *User {
	if u == nil {
		return nil
	}
	v := *u
	return &v
}

func (a *App) findNetworkLocked(id string) *Network {
	for _, n := range a.state.Networks {
		if n.ID == id {
			return n
		}
	}
	return nil
}

func (a *App) networksForLocked(user *User) []*Network {
	out := make([]*Network, 0)
	for _, n := range a.state.Networks {
		if user.Role == "admin" || n.OwnerID == user.ID {
			out = append(out, n)
		}
	}
	return out
}

func (a *App) canAccessNetworkLocked(user *User, net *Network) bool {
	if user == nil || net == nil {
		return false
	}
	return user.Role == "admin" || net.OwnerID == user.ID
}

func randomBytes(n int) ([]byte, error) {
	b := make([]byte, n)
	if _, err := rand.Read(b); err != nil {
		return nil, err
	}
	return b, nil
}

func randomHex(nBytes int) (string, error) {
	b, err := randomBytes(nBytes)
	if err != nil {
		return "", err
	}
	return hex.EncodeToString(b), nil
}

func randomToken() (string, error) {
	b, err := randomBytes(32)
	if err != nil {
		return "", err
	}
	return base64.RawURLEncoding.EncodeToString(b), nil
}

func sha256Hex(s string) string {
	h := sha256.Sum256([]byte(s))
	return hex.EncodeToString(h[:])
}

// ---------- password hashing (PBKDF2-HMAC-SHA256) ----------

func pbkdf2SHA256(password, salt []byte, iter, keyLen int) []byte {
	prf := hmac.New(sha256.New, password)
	hashLen := prf.Size()
	numBlocks := (keyLen + hashLen - 1) / hashLen
	dk := make([]byte, 0, numBlocks*hashLen)
	U := make([]byte, hashLen)
	T := make([]byte, hashLen)
	for block := 1; block <= numBlocks; block++ {
		prf.Reset()
		prf.Write(salt)
		prf.Write([]byte{byte(block >> 24), byte(block >> 16), byte(block >> 8), byte(block)})
		U = prf.Sum(U[:0])
		copy(T, U)
		for n := 2; n <= iter; n++ {
			prf.Reset()
			prf.Write(U)
			U = prf.Sum(U[:0])
			for i := range T {
				T[i] ^= U[i]
			}
		}
		dk = append(dk, T...)
	}
	return dk[:keyLen]
}

func hashPassword(password string) (string, error) {
	salt, err := randomBytes(16)
	if err != nil {
		return "", err
	}
	key := pbkdf2SHA256([]byte(password), salt, pbkdf2Iterations, 32)
	return fmt.Sprintf("pbkdf2$%d$%s$%s", pbkdf2Iterations, hex.EncodeToString(salt), hex.EncodeToString(key)), nil
}

func verifyPassword(encoded, password string) bool {
	parts := strings.Split(encoded, "$")
	if len(parts) != 4 || parts[0] != "pbkdf2" {
		return false
	}
	var iter int
	if _, err := fmt.Sscanf(parts[1], "%d", &iter); err != nil || iter < 10000 || iter > 5000000 {
		return false
	}
	salt, err1 := hex.DecodeString(parts[2])
	want, err2 := hex.DecodeString(parts[3])
	if err1 != nil || err2 != nil || len(salt) < 8 || len(want) == 0 {
		return false
	}
	got := pbkdf2SHA256([]byte(password), salt, iter, len(want))
	return subtle.ConstantTimeCompare(got, want) == 1
}

func validatePassword(pw string) error {
	if len([]rune(pw)) < 8 {
		return errors.New("密码至少需要 8 位")
	}
	if len(pw) > 256 {
		return errors.New("密码过长（最多 256 字节）")
	}
	return nil
}

func validateUsername(username string) (string, error) {
	u := strings.ToLower(strings.TrimSpace(username))
	if !usernameRe.MatchString(u) {
		return "", errors.New("用户名需为 3–24 位，只能包含小写字母、数字、下划线和连字符，且以字母或数字开头")
	}
	if u == "admin" {
		return "", errors.New("该用户名为系统保留，请换一个")
	}
	return u, nil
}

// ---------- sessions ----------

func (a *App) cleanupSessionsLocked(now time.Time) {
	for k, s := range a.state.Sessions {
		if !now.Before(s.ExpiresAt) {
			delete(a.state.Sessions, k)
		}
	}
}

func (a *App) createSession(userID string) (string, error) {
	token, err := randomToken()
	if err != nil {
		return "", err
	}
	key := sha256Hex(token)
	now := time.Now()
	a.mu.Lock()
	defer a.mu.Unlock()
	a.cleanupSessionsLocked(now)
	a.state.Sessions[key] = Session{UserID: userID, CreatedAt: now, ExpiresAt: now.Add(sessionTTL)}
	if err := a.saveStateLocked(); err != nil {
		delete(a.state.Sessions, key)
		return "", err
	}
	return token, nil
}

// sessionUser validates a cookie value and returns a fresh copy of the user and
// the session storage key. Sliding expiry is persisted at most about once an hour.
func (a *App) sessionUser(token string) (*User, string, bool) {
	if token == "" {
		return nil, "", false
	}
	key := sha256Hex(token)
	now := time.Now()
	a.mu.Lock()
	defer a.mu.Unlock()
	sess, ok := a.state.Sessions[key]
	if !ok {
		return nil, "", false
	}
	if !now.Before(sess.ExpiresAt) {
		delete(a.state.Sessions, key)
		_ = a.saveStateLocked()
		return nil, "", false
	}
	u := a.findUserByIDLocked(sess.UserID)
	if u == nil || u.Status != "active" {
		delete(a.state.Sessions, key)
		_ = a.saveStateLocked()
		return nil, "", false
	}
	if sess.ExpiresAt.Sub(now) < sessionTTL-time.Hour {
		sess.ExpiresAt = now.Add(sessionTTL)
		a.state.Sessions[key] = sess
		if err := a.saveStateLocked(); err != nil {
			log.Printf("warn: persist session sliding expiry: %v", err)
		}
	}
	return copyUser(u), key, true
}

func (a *App) deleteSessionByToken(token string) {
	key := sha256Hex(token)
	a.mu.Lock()
	defer a.mu.Unlock()
	if _, ok := a.state.Sessions[key]; ok {
		delete(a.state.Sessions, key)
		_ = a.saveStateLocked()
	}
}

func (a *App) deleteOtherSessionsLocked(userID, keepKey string) {
	for k, s := range a.state.Sessions {
		if s.UserID == userID && k != keepKey {
			delete(a.state.Sessions, k)
		}
	}
}

func (a *App) deleteUserSessionsLocked(userID string) {
	for k, s := range a.state.Sessions {
		if s.UserID == userID {
			delete(a.state.Sessions, k)
		}
	}
}

// ---------- recovery code (in-memory only, monotonic deadline) ----------

type recoveryState struct {
	mu         sync.Mutex
	hash       [32]byte
	hasHash    bool
	used       bool
	deadline   time.Time // carries Go monotonic clock reading
	wallExpiry time.Time
}

func (a *App) issueRecovery() (string, time.Time) {
	code := generateGroupedCode(16)
	norm := normalizeCode(code)
	h := sha256.Sum256([]byte(norm))
	now := time.Now()
	exp := now.Add(recoveryTTL)
	a.rec.mu.Lock()
	a.rec.hash = h
	a.rec.hasHash = true
	a.rec.used = false
	a.rec.deadline = exp
	a.rec.wallExpiry = exp
	a.rec.mu.Unlock()
	return code, exp
}

func (a *App) recoveryStatus() (state string, remaining int, expires time.Time) {
	a.rec.mu.Lock()
	defer a.rec.mu.Unlock()
	if a.rec.used {
		return "used", 0, a.rec.wallExpiry
	}
	if !a.rec.hasHash {
		return "none", 0, a.rec.wallExpiry
	}
	if !time.Now().Before(a.rec.deadline) {
		return "expired", 0, a.rec.wallExpiry
	}
	rem := int(time.Until(a.rec.deadline).Seconds())
	if rem < 0 {
		rem = 0
	}
	return "active", rem, a.rec.wallExpiry
}

// resetAdminWithRecovery validates an unused, unexpired recovery code and resets
// the root admin password atomically. It returns a machine-readable status:
// ok, invalid, used, expired, missing.
func (a *App) resetAdminWithRecovery(code, newHash string) (string, error) {
	h := sha256.Sum256([]byte(normalizeCode(code)))
	a.rec.mu.Lock()
	defer a.rec.mu.Unlock()
	if a.rec.used {
		return "used", nil
	}
	if !a.rec.hasHash {
		return "missing", nil
	}
	if !time.Now().Before(a.rec.deadline) {
		return "expired", nil
	}
	if subtle.ConstantTimeCompare(h[:], a.rec.hash[:]) != 1 {
		return "invalid", nil
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	admin := a.findAdminLocked()
	if admin == nil {
		return "missing", errors.New("根管理员不存在")
	}
	admin.PasswordHash = newHash
	admin.UpdatedAt = time.Now()
	for k := range a.state.Sessions {
		delete(a.state.Sessions, k)
	}
	if err := a.saveStateLocked(); err != nil {
		return "", err
	}
	a.rec.used = true
	a.rec.hasHash = false
	a.rec.hash = [32]byte{}
	return "ok", nil
}

const codeAlphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789" // no 0 O 1 I L

func randomCodeChars(n int) string {
	out := make([]byte, 0, n)
	buf := make([]byte, 32)
	for len(out) < n {
		if _, err := rand.Read(buf); err != nil {
			// extremely unlikely; fall back to deterministic-ish but still random-free? fatal is safer than weak code
			panic("crypto/rand unavailable: " + err.Error())
		}
		for _, b := range buf {
			if int(b) >= 248 { // 31 * 8 = 248, reject to avoid modulo bias
				continue
			}
			out = append(out, codeAlphabet[int(b)%len(codeAlphabet)])
			if len(out) == n {
				break
			}
		}
	}
	return string(out)
}

func generateGroupedCode(length int) string {
	raw := randomCodeChars(length)
	var b strings.Builder
	for i, c := range raw {
		if i > 0 && i%4 == 0 {
			b.WriteByte('-')
		}
		b.WriteRune(c)
	}
	return b.String()
}

func generateRecoveryBlock(code string, expires time.Time) string {
	return fmt.Sprintf(`
==================== HEADNODE RECOVERY CODE ====================
  Recovery code : %s
  Valid for     : 5 minutes (until %s)
  Use at        : /admin/recover
  One-time use. Only for resetting the root administrator password.
  Flow: open /admin/recover first, then restart the container or run
        docker exec headnode headnode-admin recovery
================================================================
`, code, expires.In(time.Local).Format("2006-01-02 15:04:05 MST"))
}

// formatRecoveryBlock is referenced from supervisor.go.
func formatRecoveryBlock(code string, expires time.Time) string {
	return generateRecoveryBlock(code, expires)
}

// normalizeCode strips separators and uppercases, matching both display and input.
func normalizeCode(s string) string {
	var b strings.Builder
	for _, r := range strings.ToUpper(strings.TrimSpace(s)) {
		if (r >= 'A' && r <= 'Z') || (r >= '0' && r <= '9') {
			b.WriteRune(r)
		}
	}
	return b.String()
}

func inviteHash(code string) string {
	return sha256Hex(normalizeCode(code))
}

// generateInviteCode creates a 24h one-time activation code for admin-created users.
func generateInviteCode() string {
	return "hnact-" + generateGroupedCode(16)
}

// ---------- flash messages (per session, memory only) ----------

type Flash struct {
	Kind string
	Text string
}

func (a *App) setFlash(sessKey, kind, text string) {
	if sessKey == "" {
		return
	}
	a.flashMu.Lock()
	defer a.flashMu.Unlock()
	a.flashes[sessKey] = Flash{Kind: kind, Text: text}
}

func (a *App) popFlash(sessKey string) (Flash, bool) {
	if sessKey == "" {
		return Flash{}, false
	}
	a.flashMu.Lock()
	defer a.flashMu.Unlock()
	f, ok := a.flashes[sessKey]
	if ok {
		delete(a.flashes, sessKey)
	}
	return f, ok
}

// ---------- rate limiting ----------

type rateEntry struct {
	fails       int
	lockStep    int
	lockedUntil time.Time
}

// RateLimiter locks a key for 60s after 5 consecutive failures; every further
// failure after a lock expires doubles the lock, capped at 30 minutes.
type RateLimiter struct {
	mu sync.Mutex
	m  map[string]*rateEntry
}

func newRateLimiter() *RateLimiter {
	return &RateLimiter{m: map[string]*rateEntry{}}
}

func (r *RateLimiter) Check(key string) (bool, int) {
	r.mu.Lock()
	defer r.mu.Unlock()
	e := r.m[key]
	if e == nil {
		return true, 0
	}
	now := time.Now()
	if now.Before(e.lockedUntil) {
		sec := int(time.Until(e.lockedUntil).Seconds()) + 1
		if sec < 1 {
			sec = 1
		}
		return false, sec
	}
	return true, 0
}

func (r *RateLimiter) Fail(key string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	now := time.Now()
	e := r.m[key]
	if e == nil {
		e = &rateEntry{}
		r.m[key] = e
	}
	if now.Before(e.lockedUntil) {
		return
	}
	e.fails++
	if e.lockStep > 0 || e.fails >= 5 {
		d := time.Minute << e.lockStep
		if d > 30*time.Minute || d <= 0 {
			d = 30 * time.Minute
		}
		e.lockedUntil = now.Add(d)
		e.lockStep++
		e.fails = 0
	}
}

func (r *RateLimiter) Reset(key string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	delete(r.m, key)
}

// DailyLimiter caps how many attempts a key may make in a sliding window.
type DailyLimiter struct {
	mu sync.Mutex
	m  map[string][]time.Time
}

func newDailyLimiter() *DailyLimiter {
	return &DailyLimiter{m: map[string][]time.Time{}}
}

func (d *DailyLimiter) Allow(key string, limit int, window time.Duration) (bool, int) {
	d.mu.Lock()
	defer d.mu.Unlock()
	now := time.Now()
	cutoff := now.Add(-window)
	list := d.m[key]
	kept := list[:0]
	for _, t := range list {
		if t.After(cutoff) {
			kept = append(kept, t)
		}
	}
	if len(kept) >= limit {
		d.m[key] = kept
		retry := int(kept[0].Add(window).Sub(now).Seconds()) + 1
		if retry < 1 {
			retry = 1
		}
		return false, retry
	}
	kept = append(kept, now)
	d.m[key] = kept
	return true, 0
}