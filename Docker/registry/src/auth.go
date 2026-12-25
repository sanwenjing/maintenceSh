package main

import (
	"bufio"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"hash"
	"io"
	"math/big"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
	"unicode/utf8"
)

// ---------- 密码哈希（PBKDF2-HMAC-SHA256，纯标准库） ----------

const pbkdf2Iter = 200000

func pbkdf2Key(password, salt []byte, iter, keyLen int, h func() hash.Hash) []byte {
	prf := hmac.New(h, password)
	hashLen := prf.Size()
	numBlocks := (keyLen + hashLen - 1) / hashLen
	var buf [4]byte
	dk := make([]byte, 0, numBlocks*hashLen)
	U := make([]byte, hashLen)
	for block := 1; block <= numBlocks; block++ {
		prf.Reset()
		prf.Write(salt)
		binary.BigEndian.PutUint32(buf[:], uint32(block))
		prf.Write(buf[:])
		dk = prf.Sum(dk)
		T := dk[len(dk)-hashLen:]
		copy(U, T)
		for n := 2; n <= iter; n++ {
			prf.Reset()
			prf.Write(U)
			U = U[:0]
			U = prf.Sum(U)
			for x := range U {
				T[x] ^= U[x]
			}
		}
	}
	return dk[:keyLen]
}

func sha256hex(s string) string {
	h := sha256.Sum256([]byte(s))
	return hex.EncodeToString(h[:])
}

func hashPassword(pw string) string {
	salt := make([]byte, 16)
	_, _ = rand.Read(salt)
	dk := pbkdf2Key([]byte(pw), salt, pbkdf2Iter, 32, sha256.New)
	return fmt.Sprintf("pbkdf2$%d$%s$%s", pbkdf2Iter, hex.EncodeToString(salt), hex.EncodeToString(dk))
}

func verifyPassword(stored, pw string) bool {
	parts := strings.Split(stored, "$")
	if len(parts) != 4 || parts[0] != "pbkdf2" {
		return false
	}
	iter, err := strconv.Atoi(parts[1])
	if err != nil || iter <= 0 || iter > 2000000 {
		return false
	}
	salt, err := hex.DecodeString(parts[2])
	if err != nil {
		return false
	}
	want, err := hex.DecodeString(parts[3])
	if err != nil || len(want) == 0 {
		return false
	}
	dk := pbkdf2Key([]byte(pw), salt, iter, len(want), sha256.New)
	return subtle.ConstantTimeCompare(dk, want) == 1
}

var dummyHash = hashPassword("registry-admin-dummy-password")

func checkPasswordPolicy(pw string) error {
	n := utf8.RuneCountInString(pw)
	if n < 8 {
		return errors.New("密码至少 8 位")
	}
	if n > 200 {
		return errors.New("密码过长")
	}
	return nil
}

// ---------- 类型 ----------

type User struct {
	Username          string `json:"username"`
	Role              string `json:"role"`
	Password          string `json:"password"`
	Disabled          bool   `json:"disabled"`
	Email             string `json:"email,omitempty"`
	EmailVerifiedAt   string `json:"email_verified_at,omitempty"`
	CreatedAt         string `json:"created_at"`
	UpdatedAt         string `json:"updated_at"`
	PasswordChangedAt string `json:"password_changed_at,omitempty"`
}

func (u *User) Public() map[string]any {
	return map[string]any{
		"username": u.Username, "role": u.Role, "disabled": u.Disabled,
		"email": u.Email, "email_verified": u.EmailVerifiedAt != "",
		"created_at": u.CreatedAt, "updated_at": u.UpdatedAt,
	}
}

type Session struct {
	IDHash    string `json:"id_hash"`
	Username  string `json:"username"`
	CreatedAt string `json:"created_at"`
	ExpiresAt string `json:"expires_at"`
}

type APIToken struct {
	ID         string `json:"id"`
	Name       string `json:"name"`
	User       string `json:"user"`
	Prefix     string `json:"prefix"`
	Hash       string `json:"hash"`
	Scope      string `json:"scope"` // full | read
	CreatedAt  string `json:"created_at"`
	ExpiresAt  string `json:"expires_at"`
	RevokedAt  string `json:"revoked_at,omitempty"`
	LastUsedAt string `json:"last_used_at,omitempty"`
}

type AuditEntry struct {
	Time      string `json:"time"`
	ActorType string `json:"actor_type"`
	ActorID   string `json:"actor_id"`
	IP        string `json:"ip"`
	Action    string `json:"action"`
	Result    string `json:"result"`
	Detail    string `json:"detail,omitempty"`
}

var (
	errSetupDone      = errors.New("setup already done")
	errNotFound       = errors.New("not found")
	errConflict       = errors.New("conflict")
	errBadOldPassword = errors.New("bad old password")
	errEmailTaken     = errors.New("邮箱已被注册")
	errUsernameTaken  = errors.New("用户名已被占用")
)

func nowStr() string { return time.Now().Format(time.RFC3339) }

func readJSONFile(path string, v any) error {
	b, err := os.ReadFile(path)
	if err != nil {
		return err
	}
	return json.Unmarshal(b, v)
}

func writeFileAtomic(path string, data []byte, perm os.FileMode) error {
	dir := filepath.Dir(path)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	tmp, err := os.CreateTemp(dir, ".tmp-*")
	if err != nil {
		return err
	}
	name := tmp.Name()
	defer os.Remove(name)
	if _, err := tmp.Write(data); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Chmod(perm); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	return os.Rename(name, path)
}

// ---------- AuthStore ----------

type failState struct {
	Fails     int
	LockUntil time.Time
	Backoff   time.Duration
}

type AuthStore struct {
	dir string

	mu          sync.Mutex
	users       map[string]*User
	sessions    map[string]*Session
	tokens      map[string]*APIToken
	tokenByHash map[string]*APIToken

	recoverMu      sync.Mutex
	recoverHash    string
	recoverStart   time.Time
	recoverExpires time.Time

	limitMu sync.Mutex
	fails   map[string]*failState

	auditMu sync.Mutex
}

func newAuthStore(dir string) *AuthStore {
	s := &AuthStore{
		dir:         dir,
		users:       map[string]*User{},
		sessions:    map[string]*Session{},
		tokens:      map[string]*APIToken{},
		tokenByHash: map[string]*APIToken{},
		fails:       map[string]*failState{},
	}
	var uf struct {
		Users []*User `json:"users"`
	}
	if err := readJSONFile(filepath.Join(dir, "users.json"), &uf); err == nil {
		for _, u := range uf.Users {
			if u != nil {
				s.users[u.Username] = u
			}
		}
	}
	var sf struct {
		Sessions []*Session `json:"sessions"`
	}
	if err := readJSONFile(filepath.Join(dir, "sessions.json"), &sf); err == nil {
		for _, x := range sf.Sessions {
			if x != nil {
				s.sessions[x.IDHash] = x
			}
		}
	}
	var tf struct {
		Tokens []*APIToken `json:"tokens"`
	}
	if err := readJSONFile(filepath.Join(dir, "tokens.json"), &tf); err == nil {
		for _, t := range tf.Tokens {
			if t != nil {
				s.tokens[t.ID] = t
				s.tokenByHash[t.Hash] = t
			}
		}
	}
	return s
}

func (s *AuthStore) saveUsersLocked() {
	names := make([]string, 0, len(s.users))
	for n := range s.users {
		names = append(names, n)
	}
	sort.Strings(names)
	list := make([]*User, 0, len(names))
	for _, n := range names {
		list = append(list, s.users[n])
	}
	b, _ := json.MarshalIndent(map[string]any{"users": list}, "", "  ")
	_ = writeFileAtomic(filepath.Join(s.dir, "users.json"), b, 0o600)
}

func (s *AuthStore) saveSessionsLocked() {
	list := make([]*Session, 0, len(s.sessions))
	for _, x := range s.sessions {
		list = append(list, x)
	}
	sort.Slice(list, func(i, j int) bool { return list[i].CreatedAt < list[j].CreatedAt })
	b, _ := json.MarshalIndent(map[string]any{"sessions": list}, "", "  ")
	_ = writeFileAtomic(filepath.Join(s.dir, "sessions.json"), b, 0o600)
}

func (s *AuthStore) saveTokensLocked() {
	list := make([]*APIToken, 0, len(s.tokens))
	for _, t := range s.tokens {
		list = append(list, t)
	}
	sort.Slice(list, func(i, j int) bool { return list[i].CreatedAt < list[j].CreatedAt })
	b, _ := json.MarshalIndent(map[string]any{"tokens": list}, "", "  ")
	_ = writeFileAtomic(filepath.Join(s.dir, "tokens.json"), b, 0o600)
}

func (s *AuthStore) SetupRequired() bool {
	s.mu.Lock()
	defer s.mu.Unlock()
	_, ok := s.users["admin"]
	return !ok
}

func (s *AuthStore) setupAdmin(pw string) error {
	ph := hashPassword(pw)
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, exists := s.users["admin"]; exists {
		return errSetupDone
	}
	now := nowStr()
	s.users["admin"] = &User{Username: "admin", Role: "admin", Password: ph, CreatedAt: now, UpdatedAt: now, PasswordChangedAt: now}
	s.saveUsersLocked()
	return nil
}

func (s *AuthStore) findUser(name string) *User {
	s.mu.Lock()
	defer s.mu.Unlock()
	u := s.users[name]
	if u == nil {
		return nil
	}
	c := *u
	return &c
}

func (s *AuthStore) listUsers() []map[string]any {
	s.mu.Lock()
	defer s.mu.Unlock()
	names := make([]string, 0, len(s.users))
	for n := range s.users {
		names = append(names, n)
	}
	sort.Strings(names)
	out := make([]map[string]any, 0, len(names))
	for _, n := range names {
		out = append(out, s.users[n].Public())
	}
	return out
}

// createSession 返回给浏览器的 cookie 值；服务端只保存它的 sha256。
func (s *AuthStore) createSession(username string) string {
	raw := make([]byte, 32)
	_, _ = rand.Read(raw)
	val := base64.RawURLEncoding.EncodeToString(raw)
	h := sha256hex(val)
	now := time.Now()
	s.mu.Lock()
	defer s.mu.Unlock()
	s.sessions[h] = &Session{IDHash: h, Username: username, CreatedAt: now.Format(time.RFC3339), ExpiresAt: now.Add(12 * time.Hour).Format(time.RFC3339)}
	for k, v := range s.sessions {
		if exp, err := time.Parse(time.RFC3339, v.ExpiresAt); err == nil && now.After(exp) {
			delete(s.sessions, k)
		}
	}
	s.saveSessionsLocked()
	return val
}

func (s *AuthStore) sessionUser(cookieVal string) *User {
	h := sha256hex(cookieVal)
	s.mu.Lock()
	defer s.mu.Unlock()
	sess, ok := s.sessions[h]
	if !ok {
		return nil
	}
	exp, err := time.Parse(time.RFC3339, sess.ExpiresAt)
	if err != nil || time.Now().After(exp) {
		delete(s.sessions, h)
		s.saveSessionsLocked()
		return nil
	}
	u := s.users[sess.Username]
	if u == nil || u.Disabled {
		return nil
	}
	if time.Until(exp) < 6*time.Hour {
		sess.ExpiresAt = time.Now().Add(12 * time.Hour).Format(time.RFC3339)
		s.saveSessionsLocked()
	}
	c := *u
	return &c
}

func (s *AuthStore) destroySession(cookieVal string) {
	h := sha256hex(cookieVal)
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, ok := s.sessions[h]; ok {
		delete(s.sessions, h)
		s.saveSessionsLocked()
	}
}

func (s *AuthStore) destroyUserSessions(username, keepHash string) {
	s.mu.Lock()
	defer s.mu.Unlock()
	changed := false
	for k, sess := range s.sessions {
		if sess.Username == username && k != keepHash {
			delete(s.sessions, k)
			changed = true
		}
	}
	if changed {
		s.saveSessionsLocked()
	}
}

func (s *AuthStore) changePassword(username, oldPw, newPw, keepSessionHash string) error {
	u := s.findUser(username)
	if u == nil || !verifyPassword(u.Password, oldPw) {
		return errBadOldPassword
	}
	ph := hashPassword(newPw)
	s.mu.Lock()
	defer s.mu.Unlock()
	cur := s.users[username]
	if cur == nil {
		return errNotFound
	}
	now := nowStr()
	cur.Password = ph
	cur.UpdatedAt = now
	cur.PasswordChangedAt = now
	for k, sess := range s.sessions {
		if sess.Username == username && k != keepSessionHash {
			delete(s.sessions, k)
		}
	}
	s.saveUsersLocked()
	s.saveSessionsLocked()
	return nil
}

// ---------- 用户管理 ----------

var usernameRe = regexp.MustCompile(`^[a-z][a-z0-9_-]{1,31}$`)

func (s *AuthStore) createUser(username, password string) (*User, error) {
	return s.createUserWithEmail(username, password, "", false)
}

// findUserByEmail 按邮箱（不区分大小写）找用户（含被禁用/ admin，由调用方判断）
func (s *AuthStore) findUserByEmail(email string) *User {
	email = strings.TrimSpace(email)
	if email == "" {
		return nil
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	for _, u := range s.users {
		if u.Email != "" && strings.EqualFold(u.Email, email) {
			c := *u
			return &c
		}
	}
	return nil
}

// createUserWithEmail admin 建用户：邮箱可选，填了即视为已验证
func (s *AuthStore) createUserWithEmail(username, password, email string, verified bool) (*User, error) {
	if username == "admin" || username == "anonymous" || !usernameRe.MatchString(username) {
		return nil, fmt.Errorf("%w: 用户名需以小写字母开头，只含小写字母/数字/_/-，长度 2~32", errConflict)
	}
	ph := hashPassword(password)
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, ok := s.users[username]; ok {
		return nil, fmt.Errorf("%w: 用户已存在", errConflict)
	}
	if email != "" {
		for _, x := range s.users {
			if x.Email != "" && strings.EqualFold(x.Email, email) {
				return nil, fmt.Errorf("%w: 邮箱已被其他用户使用", errEmailTaken)
			}
		}
	}
	now := nowStr()
	u := &User{Username: username, Role: "user", Password: ph, Email: email, CreatedAt: now, UpdatedAt: now, PasswordChangedAt: now}
	if email != "" && verified {
		u.EmailVerifiedAt = now
	}
	s.users[username] = u
	s.saveUsersLocked()
	c := *u
	return &c, nil
}

// registerUser 自助注册（邮箱验证码已验证通过后调用）：角色固定 user，邮箱已验证
func (s *AuthStore) registerUser(username, password, email string) (*User, error) {
	ph := hashPassword(password)
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, ok := s.users[username]; ok {
		return nil, errUsernameTaken
	}
	for _, x := range s.users {
		if x.Email != "" && strings.EqualFold(x.Email, email) {
			return nil, errEmailTaken
		}
	}
	now := nowStr()
	u := &User{Username: username, Role: "user", Password: ph, Email: email, EmailVerifiedAt: now, CreatedAt: now, UpdatedAt: now, PasswordChangedAt: now}
	s.users[username] = u
	s.saveUsersLocked()
	c := *u
	return &c, nil
}

// setUserEmail 设置/清空用户邮箱（admin 代设或本人验证码绑定）；email 非空即标记已验证
func (s *AuthStore) setUserEmail(username, email string, verified bool) error {
	email = strings.ToLower(strings.TrimSpace(email))
	s.mu.Lock()
	defer s.mu.Unlock()
	u := s.users[username]
	if u == nil {
		return errNotFound
	}
	if email != "" {
		for _, x := range s.users {
			if x.Username != username && x.Email != "" && strings.EqualFold(x.Email, email) {
				return errEmailTaken
			}
		}
	}
	now := nowStr()
	u.Email = email
	if email == "" {
		u.EmailVerifiedAt = ""
	} else if verified || u.EmailVerifiedAt == "" {
		u.EmailVerifiedAt = now
	}
	u.UpdatedAt = now
	s.saveUsersLocked()
	return nil
}

// resetPasswordByEmail 邮箱验证码找回密码：重置密码、踢掉全部会话、作废全部 API 令牌。
// 只对启用中的普通用户生效（admin 不参与邮箱找回）。
func (s *AuthStore) resetPasswordByEmail(email, newPw string) (string, error) {
	ph := hashPassword(newPw)
	s.mu.Lock()
	defer s.mu.Unlock()
	var u *User
	for _, x := range s.users {
		if x.Email != "" && strings.EqualFold(x.Email, email) {
			u = x
			break
		}
	}
	if u == nil || u.Username == "admin" || u.Disabled {
		return "", errNotFound
	}
	now := nowStr()
	u.Password = ph
	u.UpdatedAt = now
	u.PasswordChangedAt = now
	for k, sess := range s.sessions {
		if sess.Username == u.Username {
			delete(s.sessions, k)
		}
	}
	tokensChanged := false
	for _, t := range s.tokens {
		if t.User == u.Username && t.RevokedAt == "" {
			t.RevokedAt = now
			tokensChanged = true
		}
	}
	s.saveUsersLocked()
	s.saveSessionsLocked()
	if tokensChanged {
		s.saveTokensLocked()
	}
	return u.Username, nil
}

func (s *AuthStore) resetUserPassword(username, password string) error {
	ph := hashPassword(password)
	s.mu.Lock()
	defer s.mu.Unlock()
	u := s.users[username]
	if u == nil {
		return errNotFound
	}
	now := nowStr()
	u.Password = ph
	u.UpdatedAt = now
	u.PasswordChangedAt = now
	for k, sess := range s.sessions {
		if sess.Username == username {
			delete(s.sessions, k)
		}
	}
	s.saveUsersLocked()
	s.saveSessionsLocked()
	return nil
}

func (s *AuthStore) setUserDisabled(username string, disabled bool) error {
	if username == "admin" {
		return fmt.Errorf("%w: 不能禁用 admin", errConflict)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	u := s.users[username]
	if u == nil {
		return errNotFound
	}
	u.Disabled = disabled
	u.UpdatedAt = nowStr()
	if disabled {
		for k, sess := range s.sessions {
			if sess.Username == username {
				delete(s.sessions, k)
			}
		}
		s.saveSessionsLocked()
	}
	s.saveUsersLocked()
	return nil
}

func (s *AuthStore) deleteUser(username string) error {
	if username == "admin" {
		return fmt.Errorf("%w: 不能删除 admin", errConflict)
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, ok := s.users[username]; !ok {
		return errNotFound
	}
	delete(s.users, username)
	for k, sess := range s.sessions {
		if sess.Username == username {
			delete(s.sessions, k)
		}
	}
	for id, t := range s.tokens {
		if t.User == username {
			delete(s.tokenByHash, t.Hash)
			delete(s.tokens, id)
		}
	}
	s.saveUsersLocked()
	s.saveSessionsLocked()
	s.saveTokensLocked()
	return nil
}

// ---------- API 令牌 ----------

func (s *AuthStore) createToken(user, name, scope string, days int) (string, *APIToken) {
	raw := make([]byte, 24)
	_, _ = rand.Read(raw)
	secret := "rak_" + hex.EncodeToString(raw)
	now := time.Now()
	tok := &APIToken{
		ID: "t_" + randHex(5), Name: name, User: user, Prefix: secret[:10],
		Hash: sha256hex(secret), Scope: scope,
		CreatedAt: now.Format(time.RFC3339),
		ExpiresAt: now.Add(time.Duration(days) * 24 * time.Hour).Format(time.RFC3339),
	}
	s.mu.Lock()
	s.tokens[tok.ID] = tok
	s.tokenByHash[tok.Hash] = tok
	s.saveTokensLocked()
	s.mu.Unlock()
	c := *tok
	return secret, &c
}

var zeroTime time.Time

func parseTimeOK(s string) time.Time {
	t, err := time.Parse(time.RFC3339, s)
	if err != nil {
		return zeroTime
	}
	return t
}

func (s *AuthStore) tokenAuth(secret string) (*APIToken, *User) {
	h := sha256hex(secret)
	s.mu.Lock()
	defer s.mu.Unlock()
	tok := s.tokenByHash[h]
	if tok == nil {
		return nil, nil
	}
	if tok.RevokedAt != "" {
		return nil, nil
	}
	exp := parseTimeOK(tok.ExpiresAt)
	if exp.IsZero() || time.Now().After(exp) {
		return nil, nil
	}
	u := s.users[tok.User]
	if u == nil || u.Disabled {
		return nil, nil
	}
	if tok.LastUsedAt == "" || time.Since(parseTimeOK(tok.LastUsedAt)) > time.Minute {
		tok.LastUsedAt = nowStr()
		s.saveTokensLocked()
	}
	tc := *tok
	uc := *u
	return &tc, &uc
}

func tokenView(t *APIToken) map[string]any {
	now := time.Now()
	exp := parseTimeOK(t.ExpiresAt)
	expired := t.RevokedAt == "" && (exp.IsZero() || now.After(exp))
	state := "active"
	if t.RevokedAt != "" {
		state = "revoked"
	} else if expired {
		state = "expired"
	}
	return map[string]any{
		"id": t.ID, "name": t.Name, "user": t.User, "prefix": t.Prefix, "scope": t.Scope,
		"created_at": t.CreatedAt, "expires_at": t.ExpiresAt, "revoked_at": t.RevokedAt,
		"last_used_at": t.LastUsedAt, "expired": expired, "state": state,
	}
}

func (s *AuthStore) listTokens(user string, all bool) []map[string]any {
	s.mu.Lock()
	defer s.mu.Unlock()
	list := make([]*APIToken, 0, len(s.tokens))
	for _, t := range s.tokens {
		if all || t.User == user {
			list = append(list, t)
		}
	}
	sort.Slice(list, func(i, j int) bool { return list[i].CreatedAt > list[j].CreatedAt })
	out := make([]map[string]any, 0, len(list))
	for _, t := range list {
		out = append(out, tokenView(t))
	}
	return out
}

func (s *AuthStore) revokeToken(id string) (*APIToken, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	t := s.tokens[id]
	if t == nil {
		return nil, errNotFound
	}
	if t.RevokedAt == "" {
		t.RevokedAt = nowStr()
		s.saveTokensLocked()
	}
	c := *t
	return &c, nil
}

func (s *AuthStore) deleteToken(id string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	t := s.tokens[id]
	if t == nil {
		return errNotFound
	}
	if t.RevokedAt == "" {
		return fmt.Errorf("%w: 令牌尚未作废，先作废再删除", errConflict)
	}
	delete(s.tokens, id)
	delete(s.tokenByHash, t.Hash)
	s.saveTokensLocked()
	return nil
}

// ---------- 限速 ----------

const (
	rateThreshold = 5
	rateBaseLock  = 60 * time.Second
	rateMaxLock   = 30 * time.Minute
)

func (s *AuthStore) RateCheck(key string) (bool, int) {
	s.limitMu.Lock()
	defer s.limitMu.Unlock()
	st := s.fails[key]
	if st == nil {
		return true, 0
	}
	if time.Now().Before(st.LockUntil) {
		sec := int(time.Until(st.LockUntil).Seconds()) + 1
		if sec < 1 {
			sec = 1
		}
		return false, sec
	}
	return true, 0
}

func (s *AuthStore) RateFail(key string) {
	s.limitMu.Lock()
	defer s.limitMu.Unlock()
	st := s.fails[key]
	if st == nil {
		st = &failState{}
		s.fails[key] = st
	}
	st.Fails++
	if st.Fails >= rateThreshold {
		if st.Backoff == 0 {
			st.Backoff = rateBaseLock
		} else {
			st.Backoff *= 2
			if st.Backoff > rateMaxLock {
				st.Backoff = rateMaxLock
			}
		}
		st.LockUntil = time.Now().Add(st.Backoff)
	}
}

func (s *AuthStore) RateSuccess(key string) {
	s.limitMu.Lock()
	defer s.limitMu.Unlock()
	delete(s.fails, key)
}

// ---------- 恢复码 ----------

const recoverAlphabet = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"

func (s *AuthStore) startRecovery(start time.Time) string {
	b := make([]byte, 16)
	for i := range b {
		n, _ := rand.Int(rand.Reader, big.NewInt(int64(len(recoverAlphabet))))
		b[i] = recoverAlphabet[n.Int64()]
	}
	code := fmt.Sprintf("%s-%s-%s-%s", b[0:4], b[4:8], b[8:12], b[12:16])
	s.recoverMu.Lock()
	s.recoverHash = sha256hex(strings.ToUpper(strings.ReplaceAll(code, "-", "")))
	s.recoverStart = start
	s.recoverExpires = start.Add(5 * time.Minute)
	s.recoverMu.Unlock()
	return code
}

func (s *AuthStore) recoverInfo() (open bool, remainingSec int, startedAt, expiresAt string) {
	s.recoverMu.Lock()
	defer s.recoverMu.Unlock()
	if s.recoverHash == "" || s.recoverStart.IsZero() {
		return false, 0, "", ""
	}
	startedAt = s.recoverStart.Format(time.RFC3339)
	expiresAt = s.recoverExpires.Format(time.RFC3339)
	elapsed := time.Since(s.recoverStart)
	if elapsed >= 5*time.Minute {
		return false, 0, startedAt, expiresAt
	}
	return true, int((5*time.Minute - elapsed).Seconds()), startedAt, expiresAt
}

func (s *AuthStore) recoverAdmin(code, newPw string) error {
	norm := strings.ToUpper(strings.NewReplacer("-", "", " ", "", "\t", "").Replace(strings.TrimSpace(code)))
	h := sha256hex(norm)
	s.recoverMu.Lock()
	ok := s.recoverHash != "" && !s.recoverStart.IsZero() && time.Since(s.recoverStart) < 5*time.Minute && subtle.ConstantTimeCompare([]byte(h), []byte(s.recoverHash)) == 1
	if ok {
		s.recoverHash = ""
	}
	s.recoverMu.Unlock()
	if !ok {
		return errors.New("恢复码无效或已过期")
	}
	ph := hashPassword(newPw)
	s.mu.Lock()
	defer s.mu.Unlock()
	u := s.users["admin"]
	if u == nil {
		return errors.New("admin 不存在")
	}
	now := nowStr()
	u.Password = ph
	u.UpdatedAt = now
	u.PasswordChangedAt = now
	for k, sess := range s.sessions {
		if sess.Username == "admin" {
			delete(s.sessions, k)
		}
	}
	s.saveUsersLocked()
	s.saveSessionsLocked()
	return nil
}

// ---------- 审计 ----------

func (s *AuthStore) Audit(e AuditEntry) {
	if e.Time == "" {
		e.Time = nowStr()
	}
	b, _ := json.Marshal(e)
	s.auditMu.Lock()
	defer s.auditMu.Unlock()
	f, err := os.OpenFile(filepath.Join(s.dir, "audit.jsonl"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err == nil {
		_, _ = f.Write(append(b, '\n'))
		f.Close()
	}
}

func (s *AuthStore) ReadAudit(limit, offset int) ([]AuditEntry, int) {
	f, err := os.Open(filepath.Join(s.dir, "audit.jsonl"))
	if err != nil {
		return []AuditEntry{}, 0
	}
	defer f.Close()
	var all []AuditEntry
	sc := bufio.NewScanner(f)
	sc.Buffer(make([]byte, 64*1024), 1<<20)
	for sc.Scan() {
		var e AuditEntry
		if json.Unmarshal(sc.Bytes(), &e) == nil {
			all = append(all, e)
		}
	}
	total := len(all)
	out := []AuditEntry{}
	for i := total - 1 - offset; i >= 0 && len(out) < limit; i-- {
		out = append(out, all[i])
	}
	return out, total
}

// ---------- 认证相关 handler ----------

func setSessionCookie(w http.ResponseWriter, val string) {
	http.SetCookie(w, &http.Cookie{Name: "ra_session", Value: val, Path: "/", HttpOnly: true, SameSite: http.SameSiteLaxMode, MaxAge: 12 * 3600})
}

func clearSessionCookie(w http.ResponseWriter) {
	http.SetCookie(w, &http.Cookie{Name: "ra_session", Value: "", Path: "/", HttpOnly: true, SameSite: http.SameSiteLaxMode, MaxAge: -1})
}

func decodeJSONBody(r *http.Request, v any) error {
	dec := json.NewDecoder(io.LimitReader(r.Body, 1<<20))
	return dec.Decode(v)
}

func (a *App) handleAuthState(w http.ResponseWriter, r *http.Request) {
	setup := a.auth.SetupRequired()
	var user any
	if c, err := r.Cookie("ra_session"); err == nil && c.Value != "" {
		if u := a.auth.sessionUser(c.Value); u != nil {
			user = map[string]any{"username": u.Username, "role": u.Role, "email": u.Email, "email_verified": u.EmailVerifiedAt != ""}
		}
	}
	okJSON(w, http.StatusOK, map[string]any{"setup_required": setup, "user": user})
}

func (a *App) handleAuthSetup(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Password string `json:"password"`
	}
	if err := decodeJSONBody(r, &req); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", "JSON 解析失败", nil)
		return
	}
	if err := checkPasswordPolicy(req.Password); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
		return
	}
	if !a.auth.SetupRequired() {
		errJSON(w, http.StatusConflict, "setup_done", "已完成初始化；如需重置密码请用恢复码", nil)
		return
	}
	if err := a.auth.setupAdmin(req.Password); err != nil {
		if errors.Is(err, errSetupDone) {
			errJSON(w, http.StatusConflict, "setup_done", "已完成初始化", nil)
			return
		}
		errJSON(w, http.StatusInternalServerError, "internal", err.Error(), nil)
		return
	}
	val := a.auth.createSession("admin")
	setSessionCookie(w, val)
	a.auth.Audit(AuditEntry{ActorType: "human", ActorID: "admin", IP: clientIP(r), Action: "auth_setup", Result: "ok"})
	okJSON(w, http.StatusOK, map[string]any{"user": map[string]any{"username": "admin", "role": "admin"}})
}

func (a *App) handleAuthLogin(w http.ResponseWriter, r *http.Request) {
	var req struct {
		Username string `json:"username"`
		Password string `json:"password"`
	}
	if err := decodeJSONBody(r, &req); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", "JSON 解析失败", nil)
		return
	}
	ip := clientIP(r)
	if allowed, retry := a.auth.RateCheck("login:" + ip); !allowed {
		w.Header().Set("Retry-After", strconv.Itoa(retry))
		errJSON(w, http.StatusTooManyRequests, "rate_limited", fmt.Sprintf("失败次数过多，请 %d 秒后再试", retry), map[string]any{"retry_after_sec": retry})
		return
	}
	u := a.auth.findUser(req.Username)
	ok := false
	if u != nil && !u.Disabled {
		ok = verifyPassword(u.Password, req.Password)
	} else {
		verifyPassword(dummyHash, req.Password)
	}
	if !ok {
		a.auth.RateFail("login:" + ip)
		a.auth.Audit(AuditEntry{ActorType: "human", ActorID: req.Username, IP: ip, Action: "login", Result: "fail"})
		errJSON(w, http.StatusUnauthorized, "invalid_credentials", "用户名或密码错误", nil)
		return
	}
	a.auth.RateSuccess("login:" + ip)
	val := a.auth.createSession(u.Username)
	setSessionCookie(w, val)
	a.auth.Audit(AuditEntry{ActorType: "human", ActorID: u.Username, IP: ip, Action: "login", Result: "ok"})
	okJSON(w, http.StatusOK, map[string]any{"user": map[string]any{"username": u.Username, "role": u.Role}})
}

func (a *App) handleAuthLogout(w http.ResponseWriter, r *http.Request) {
	if c, err := r.Cookie("ra_session"); err == nil && c.Value != "" {
		a.auth.destroySession(c.Value)
	}
	clearSessionCookie(w)
	okJSON(w, http.StatusOK, map[string]any{"logged_out": true})
}

func (a *App) handleAuthChangePassword(w http.ResponseWriter, r *http.Request) {
	ctx, ok := a.authCtx(r)
	if !ok {
		errJSON(w, http.StatusUnauthorized, "unauthorized", "需要登录", nil)
		return
	}
	if ctx.Kind == "session" && !csrfOK(r) {
		errJSON(w, http.StatusForbidden, "forbidden", "CSRF 校验失败", nil)
		return
	}
	if ctx.Kind == "token" && ctx.Token.Scope == "read" {
		errJSON(w, http.StatusForbidden, "forbidden", "该令牌只有只读权限", nil)
		return
	}
	var req struct {
		OldPassword string `json:"old_password"`
		NewPassword string `json:"new_password"`
	}
	if err := decodeJSONBody(r, &req); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", "JSON 解析失败", nil)
		return
	}
	if err := checkPasswordPolicy(req.NewPassword); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
		return
	}
	keep := ""
	if c, err := r.Cookie("ra_session"); err == nil && c.Value != "" {
		keep = sha256hex(c.Value)
	}
	if err := a.auth.changePassword(ctx.User.Username, req.OldPassword, req.NewPassword, keep); err != nil {
		if errors.Is(err, errBadOldPassword) {
			errJSON(w, http.StatusBadRequest, "invalid_credentials", "原密码不正确", nil)
			return
		}
		errJSON(w, http.StatusInternalServerError, "internal", err.Error(), nil)
		return
	}
	a.audit(ctx, r, "change_password", "ok", "")
	okJSON(w, http.StatusOK, map[string]any{"changed": true})
}

func (a *App) handleAuthRecover(w http.ResponseWriter, r *http.Request) {
	ip := clientIP(r)
	if allowed, retry := a.auth.RateCheck("recover:" + ip); !allowed {
		w.Header().Set("Retry-After", strconv.Itoa(retry))
		errJSON(w, http.StatusTooManyRequests, "rate_limited", fmt.Sprintf("尝试次数过多，请 %d 秒后再试", retry), map[string]any{"retry_after_sec": retry})
		return
	}
	var req struct {
		Code        string `json:"code"`
		NewPassword string `json:"new_password"`
	}
	if err := decodeJSONBody(r, &req); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", "JSON 解析失败", nil)
		return
	}
	if err := checkPasswordPolicy(req.NewPassword); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
		return
	}
	if err := a.auth.recoverAdmin(req.Code, req.NewPassword); err != nil {
		a.auth.RateFail("recover:" + ip)
		a.auth.Audit(AuditEntry{ActorType: "recovery", ActorID: "admin", IP: ip, Action: "recover", Result: "fail"})
		errJSON(w, http.StatusUnauthorized, "invalid_code", "恢复码无效或已过期", nil)
		return
	}
	a.auth.RateSuccess("recover:" + ip)
	a.auth.Audit(AuditEntry{ActorType: "recovery", ActorID: "admin", IP: ip, Action: "recover", Result: "ok"})
	okJSON(w, http.StatusOK, map[string]any{"reset": true})
}

func (a *App) handleRecoverInfo(w http.ResponseWriter, r *http.Request) {
	open, remain, startedAt, expiresAt := a.auth.recoverInfo()
	okJSON(w, http.StatusOK, map[string]any{
		"window_open": open, "remaining_seconds": remain, "started_at": startedAt, "expires_at": expiresAt,
	})
}

func (a *App) handleMe(w http.ResponseWriter, r *http.Request) {
	ctx, ok := a.authCtx(r)
	if !ok {
		errJSON(w, http.StatusUnauthorized, "unauthorized", "未登录", nil)
		return
	}
	data := map[string]any{
		"user": map[string]any{"username": ctx.User.Username, "role": ctx.User.Role, "email": ctx.User.Email, "email_verified": ctx.User.EmailVerifiedAt != ""},
		"kind": ctx.Kind,
	}
	if ctx.Token != nil {
		data["token"] = map[string]any{"id": ctx.Token.ID, "name": ctx.Token.Name, "scope": ctx.Token.Scope}
	}
	okJSON(w, http.StatusOK, data)
}

// ---------- 用户管理 handler ----------

func (a *App) handleUsers(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	switch r.Method {
	case http.MethodGet:
		okJSON(w, http.StatusOK, map[string]any{"users": a.auth.listUsers()})
	case http.MethodPost:
		var req struct {
			Username string `json:"username"`
			Password string `json:"password"`
			Role     string `json:"role"`
			Email    string `json:"email"`
		}
		if err := decodeJSONBody(r, &req); err != nil {
			errJSON(w, http.StatusBadRequest, "bad_request", "JSON 解析失败", nil)
			return
		}
		if req.Role != "" && req.Role != "user" {
			errJSON(w, http.StatusBadRequest, "bad_request", "只能创建普通用户（角色固定为 user）", nil)
			return
		}
		if err := checkPasswordPolicy(req.Password); err != nil {
			errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
			return
		}
		email := normalizeEmail(req.Email)
		if email != "" && !validEmail(email) {
			errJSON(w, http.StatusBadRequest, "bad_request", "邮箱格式不正确", nil)
			return
		}
		u, err := a.auth.createUserWithEmail(req.Username, req.Password, email, true)
		if err != nil {
			if errors.Is(err, errEmailTaken) {
				errJSON(w, http.StatusBadRequest, "email_taken", "邮箱已被其他用户使用", nil)
				return
			}
			errJSON(w, http.StatusConflict, "conflict", err.Error(), nil)
			return
		}
		a.audit(ctx, r, "user_create", "ok", u.Username)
		okJSON(w, http.StatusCreated, map[string]any{"user": u.Public()})
	default:
		errJSON(w, http.StatusMethodNotAllowed, "bad_request", "method not allowed", nil)
	}
}

func (a *App) handleUserResetPassword(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	name := r.PathValue("u")
	var req struct {
		Password string `json:"password"`
	}
	if err := decodeJSONBody(r, &req); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", "JSON 解析失败", nil)
		return
	}
	if err := checkPasswordPolicy(req.Password); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
		return
	}
	if err := a.auth.resetUserPassword(name, req.Password); err != nil {
		if errors.Is(err, errNotFound) {
			errJSON(w, http.StatusNotFound, "not_found", "用户不存在", nil)
			return
		}
		errJSON(w, http.StatusInternalServerError, "internal", err.Error(), nil)
		return
	}
	a.audit(ctx, r, "user_reset_password", "ok", name)
	okJSON(w, http.StatusOK, map[string]any{"reset": true})
}

func (a *App) handleUserStatus(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	name := r.PathValue("u")
	var req struct {
		Disabled bool `json:"disabled"`
	}
	if err := decodeJSONBody(r, &req); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", "JSON 解析失败", nil)
		return
	}
	if err := a.auth.setUserDisabled(name, req.Disabled); err != nil {
		code := http.StatusBadRequest
		if errors.Is(err, errNotFound) {
			code = http.StatusNotFound
		} else if errors.Is(err, errConflict) {
			code = http.StatusConflict
		}
		errJSON(w, code, "conflict", err.Error(), nil)
		return
	}
	a.audit(ctx, r, "user_status", "ok", fmt.Sprintf("%s disabled=%v", name, req.Disabled))
	okJSON(w, http.StatusOK, map[string]any{"updated": true})
}

func (a *App) handleUserDelete(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	name := r.PathValue("u")
	if err := a.auth.deleteUser(name); err != nil {
		code := http.StatusBadRequest
		if errors.Is(err, errNotFound) {
			code = http.StatusNotFound
		} else if errors.Is(err, errConflict) {
			code = http.StatusConflict
		}
		errJSON(w, code, "conflict", err.Error(), nil)
		return
	}
	a.audit(ctx, r, "user_delete", "ok", name)
	okJSON(w, http.StatusOK, map[string]any{"deleted": true})
}

// ---------- 令牌 handler ----------

func (a *App) handleTokens(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	switch r.Method {
	case http.MethodGet:
		isAdmin := ctx.User.Role == "admin"
		okJSON(w, http.StatusOK, map[string]any{"tokens": a.auth.listTokens(ctx.User.Username, isAdmin)})
	case http.MethodPost:
		var req struct {
			Name        string `json:"name"`
			Scope       string `json:"scope"`
			ExpiresDays int    `json:"expires_days"`
		}
		if err := decodeJSONBody(r, &req); err != nil {
			errJSON(w, http.StatusBadRequest, "bad_request", "JSON 解析失败", nil)
			return
		}
		req.Name = strings.TrimSpace(req.Name)
		if req.Name == "" || utf8.RuneCountInString(req.Name) > 40 {
			errJSON(w, http.StatusBadRequest, "bad_request", "令牌名称必填，最长 40 字", nil)
			return
		}
		if req.Scope == "" {
			req.Scope = "full"
		}
		if req.Scope != "full" && req.Scope != "read" {
			errJSON(w, http.StatusBadRequest, "bad_request", "scope 只能是 full 或 read", nil)
			return
		}
		if req.ExpiresDays == 0 {
			req.ExpiresDays = 90
		}
		if req.ExpiresDays != 30 && req.ExpiresDays != 90 && req.ExpiresDays != 180 {
			errJSON(w, http.StatusBadRequest, "bad_request", "expires_days 只能是 30 / 90 / 180", nil)
			return
		}
		secret, tok := a.auth.createToken(ctx.User.Username, req.Name, req.Scope, req.ExpiresDays)
		a.audit(ctx, r, "token_create", "ok", fmt.Sprintf("%s scope=%s days=%d", tok.ID, tok.Scope, req.ExpiresDays))
		okJSON(w, http.StatusCreated, map[string]any{"token": secret, "record": tokenView(tok)})
	default:
		errJSON(w, http.StatusMethodNotAllowed, "bad_request", "method not allowed", nil)
	}
}

func (a *App) handleTokenRevoke(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	id := r.PathValue("id")
	isAdmin := ctx.User.Role == "admin"
	found := false
	for _, m := range a.auth.listTokens("", true) {
		if m["id"] == id {
			found = true
			if !isAdmin && m["user"] != ctx.User.Username {
				errJSON(w, http.StatusForbidden, "forbidden", "只能操作自己的令牌", nil)
				return
			}
			break
		}
	}
	if !found {
		errJSON(w, http.StatusNotFound, "not_found", "令牌不存在", nil)
		return
	}
	tok, err := a.auth.revokeToken(id)
	if err != nil {
		errJSON(w, http.StatusNotFound, "not_found", "令牌不存在", nil)
		return
	}
	a.audit(ctx, r, "token_revoke", "ok", id)
	okJSON(w, http.StatusOK, map[string]any{"record": tokenView(tok)})
}

func (a *App) handleTokenDelete(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	id := r.PathValue("id")
	isAdmin := ctx.User.Role == "admin"
	// 归属校验
	all := a.auth.listTokens("", true)
	found := false
	for _, m := range all {
		if m["id"] == id {
			found = true
			if !isAdmin && m["user"] != ctx.User.Username {
				errJSON(w, http.StatusForbidden, "forbidden", "只能操作自己的令牌", nil)
				return
			}
			if m["state"] == "active" || m["state"] == "expired" {
				errJSON(w, http.StatusConflict, "conflict", "请先作废再删除", nil)
				return
			}
			break
		}
	}
	if !found {
		errJSON(w, http.StatusNotFound, "not_found", "令牌不存在", nil)
		return
	}
	if err := a.auth.deleteToken(id); err != nil {
		if errors.Is(err, errConflict) {
			errJSON(w, http.StatusConflict, "conflict", err.Error(), nil)
			return
		}
		errJSON(w, http.StatusNotFound, "not_found", "令牌不存在", nil)
		return
	}
	a.audit(ctx, r, "token_delete", "ok", id)
	okJSON(w, http.StatusOK, map[string]any{"deleted": true})
}

func (a *App) handleAudit(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	limit, _ := strconv.Atoi(r.URL.Query().Get("limit"))
	if limit <= 0 {
		limit = 100
	}
	if limit > 500 {
		limit = 500
	}
	offset, _ := strconv.Atoi(r.URL.Query().Get("offset"))
	if offset < 0 {
		offset = 0
	}
	items, total := a.auth.ReadAudit(limit, offset)
	okJSON(w, http.StatusOK, map[string]any{"items": items, "total": total, "limit": limit, "offset": offset})
}