package main

import (
	"crypto"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"math/big"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// Access 是 distribution token 的 access claim 元素。
type Access struct {
	Type    string   `json:"type"`
	Name    string   `json:"name"`
	Actions []string `json:"actions"`
}

type tokenClaims struct {
	Iss    string   `json:"iss"`
	Sub    string   `json:"sub"`
	Aud    string   `json:"aud"`
	Exp    int64    `json:"exp"`
	Nbf    int64    `json:"nbf"`
	Iat    int64    `json:"iat"`
	Jti    string   `json:"jti"`
	Access []Access `json:"access,omitempty"`
}

type Signer struct {
	key     *rsa.PrivateKey
	issuer  string
	service string
	kid     string
}

// jwkThumbprint 按 RFC 7638 计算 RSA 公钥的 JWK thumbprint（base64url(sha256)）。
// distribution v3 的 token auth 用 rootcertbundle 里证书公钥的该值作为 TrustedKeys 的键，
// token header 的 kid 必须等于它，否则 registry 报 "invalid token"。
func jwkThumbprint(pub *rsa.PublicKey) string {
	e := base64.RawURLEncoding.EncodeToString(big.NewInt(int64(pub.E)).Bytes())
	n := base64.RawURLEncoding.EncodeToString(pub.N.Bytes())
	sum := sha256.Sum256([]byte(fmt.Sprintf(`{"e":"%s","kty":"RSA","n":"%s"}`, e, n)))
	return base64.RawURLEncoding.EncodeToString(sum[:])
}

func randHex(n int) string {
	b := make([]byte, n)
	_, _ = rand.Read(b)
	return hex.EncodeToString(b)
}

func loadOrCreateSigner(dir, issuer, service string) (*Signer, error) {
	keyPath := filepath.Join(dir, "signing.key")
	crtPath := filepath.Join(dir, "signing.crt")
	var key *rsa.PrivateKey
	keyPEM, errKey := os.ReadFile(keyPath)
	_, errCrt := os.Stat(crtPath)
	if errKey == nil && errCrt == nil {
		block, _ := pem.Decode(keyPEM)
		if block == nil {
			return nil, fmt.Errorf("signing.key 不是合法的 PEM")
		}
		k, err := x509.ParsePKCS1PrivateKey(block.Bytes)
		if err != nil {
			k2, err2 := x509.ParsePKCS8PrivateKey(block.Bytes)
			if err2 != nil {
				return nil, fmt.Errorf("解析 signing.key 失败: %v", err)
			}
			rsaKey, ok := k2.(*rsa.PrivateKey)
			if !ok {
				return nil, fmt.Errorf("signing.key 不是 RSA 私钥")
			}
			k = rsaKey
		}
		key = k
	} else {
		k, err := rsa.GenerateKey(rand.Reader, 2048)
		if err != nil {
			return nil, err
		}
		key = k
		serial, _ := rand.Int(rand.Reader, new(big.Int).Lsh(big.NewInt(1), 120))
		tmpl := &x509.Certificate{
			SerialNumber:          serial,
			Subject:               pkix.Name{CommonName: "registry-admin token signer", Organization: []string{"registry-admin"}},
			NotBefore:             time.Now().Add(-1 * time.Hour),
			NotAfter:              time.Now().AddDate(10, 0, 0),
			KeyUsage:              x509.KeyUsageDigitalSignature | x509.KeyUsageCertSign,
			BasicConstraintsValid: true,
			IsCA:                  true,
		}
		der, err := x509.CreateCertificate(rand.Reader, tmpl, tmpl, &key.PublicKey, key)
		if err != nil {
			return nil, err
		}
		keyBytes := pem.EncodeToMemory(&pem.Block{Type: "RSA PRIVATE KEY", Bytes: x509.MarshalPKCS1PrivateKey(key)})
		crtBytes := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})
		if err := os.WriteFile(keyPath, keyBytes, 0o600); err != nil {
			return nil, err
		}
		if err := os.WriteFile(crtPath, crtBytes, 0o644); err != nil {
			return nil, err
		}
	}
	return &Signer{key: key, issuer: issuer, service: service, kid: jwkThumbprint(&key.PublicKey)}, nil
}

func jwsB64(b []byte) string {
	return base64.RawURLEncoding.EncodeToString(b)
}

func (s *Signer) Mint(sub string, access []Access, ttl time.Duration) string {
	now := time.Now()
	claims := tokenClaims{
		Iss:    s.issuer,
		Sub:    sub,
		Aud:    s.service,
		Exp:    now.Add(ttl).Unix(),
		Nbf:    now.Add(-30 * time.Second).Unix(),
		Iat:    now.Unix(),
		Jti:    randHex(12),
		Access: access,
	}
	hb, _ := json.Marshal(map[string]string{"typ": "JWT", "alg": "RS256", "kid": s.kid})
	cb, _ := json.Marshal(claims)
	input := jwsB64(hb) + "." + jwsB64(cb)
	h := sha256.Sum256([]byte(input))
	sig, err := rsa.SignPKCS1v15(rand.Reader, s.key, crypto.SHA256, h[:])
	if err != nil {
		return ""
	}
	return input + "." + jwsB64(sig)
}

// dockerError 返回 registry 风格的错误 JSON。
func dockerError(w http.ResponseWriter, status int, code, msg string) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]any{"errors": []map[string]string{{"code": code, "message": msg}}})
}

// canPushRepo：admin 可推任意仓库；普通用户只能推自己用户名命名空间下的仓库（<username>/...）。
func canPushRepo(user *User, repo string) bool {
	if user == nil || repo == "" {
		return false
	}
	if user.Role == "admin" {
		return true
	}
	prefix := user.Username + "/"
	return strings.HasPrefix(repo, prefix) && len(repo) > len(prefix)
}

// handleDockerToken 是 distribution token auth 的 realm 端点：匿名只发 pull，登录后发 pull,push
//（普通用户 push 仅限自己命名空间 <用户名>/... 的仓库）。
func (a *App) handleDockerToken(w http.ResponseWriter, r *http.Request) {
	q := r.URL.Query()
	scopes := q["scope"]
	ip := clientIP(r)

	var user *User
	authed := false
	tokenScope := ""
	if uname, pass, ok := r.BasicAuth(); ok {
		if strings.HasPrefix(pass, "rak_") {
			if tok, u := a.auth.tokenAuth(pass); tok != nil && u != nil {
				user, authed, tokenScope = u, true, tok.Scope
			}
		} else {
			if ok, _ := a.auth.RateCheck("docker:" + ip); !ok {
				a.auth.Audit(AuditEntry{ActorType: "human", ActorID: uname, IP: ip, Action: "docker_login", Result: "fail", Detail: "rate limited"})
				w.Header().Set("WWW-Authenticate", `Basic realm="registry-admin"`)
				dockerError(w, http.StatusTooManyRequests, "TOOMANYREQUESTS", "too many failed attempts, retry later")
				return
			}
			if u := a.auth.findUser(uname); u != nil && !u.Disabled && verifyPassword(u.Password, pass) {
				a.auth.RateSuccess("docker:" + ip)
				user, authed, tokenScope = u, true, "full"
			}
		}
		if !authed {
			a.auth.RateFail("docker:" + ip)
			a.auth.Audit(AuditEntry{ActorType: "human", ActorID: uname, IP: ip, Action: "docker_login", Result: "fail"})
			w.Header().Set("WWW-Authenticate", `Basic realm="registry-admin"`)
			dockerError(w, http.StatusUnauthorized, "UNAUTHORIZED", "invalid username or password")
			return
		}
	}

	sub := "anonymous"
	allowPush := false
	allowCatalog := false
	if authed {
		sub = user.Username
		allowPush = tokenScope != "read"
		allowCatalog = user.Role == "admin"
	}

	var access []Access
	for _, sc := range scopes {
		parts := strings.SplitN(sc, ":", 3)
		if len(parts) != 3 {
			continue
		}
		typ, name := parts[0], parts[1]
		var granted []string
		addAct := func(x string) {
			for _, g := range granted {
				if g == x {
					return
				}
			}
			granted = append(granted, x)
		}
		for _, act := range strings.Split(parts[2], ",") {
			act = strings.TrimSpace(act)
			switch typ {
			case "repository":
				pushAllowed := allowPush && canPushRepo(user, name)
				switch act {
				case "pull":
					addAct("pull")
				case "push":
					if pushAllowed {
						addAct("push")
					}
				case "*":
					addAct("pull")
					if pushAllowed {
						addAct("push")
					}
				}
			case "registry":
				if (act == "*" || act == "catalog") && allowCatalog {
					addAct("*")
				}
			}
		}
		if len(granted) > 0 {
			access = append(access, Access{Type: typ, Name: name, Actions: granted})
		}
	}

	// 统计 / 缓存：推镜像（任何仓库拿到 push 授权）时清掉索引缓存，下一次页面/接口请求会重扫 registry，
// 避免刚 push 完的几分钟内首页还显示旧列表；只有纯 pull 授权才计入拉取统计（push 申请的是 pull,push 令牌）。
	pushGranted := false
	for _, ac := range access {
		if ac.Type != "repository" {
			continue
		}
		hasPull, hasPush := false, false
		for _, act := range ac.Actions {
			if act == "pull" {
				hasPull = true
			}
			if act == "push" {
				hasPush = true
			}
		}
		if hasPush {
			pushGranted = true
			continue
		}
		if hasPull {
			a.disc.RecordPull(ac.Name, ip)
		}
	}
	if pushGranted {
		a.idx.Invalidate()
	}

	tok := a.signer.Mint(sub, access, a.cfg.TokenTTL)
	if tok == "" {
		dockerError(w, http.StatusInternalServerError, "UNKNOWN", "token signing failed")
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	_ = json.NewEncoder(w).Encode(map[string]any{
		"token":        tok,
		"access_token": tok,
		"expires_in":   int(a.cfg.TokenTTL.Seconds()),
		"issued_at":    time.Now().Format(time.RFC3339),
	})
}