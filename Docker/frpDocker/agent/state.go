package main

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"sync"
)

// agentState 落在 /data/agent-state.json，容器重启后还能记住"我已经应用了哪一版"
type agentState struct {
	AppliedRev int    `json:"applied_rev"`
	ServerAddr string `json:"server_addr"`
	ServerPort int    `json:"server_port"`
	TLS        int    `json:"tls"`
	TokenHash  string `json:"token_hash"`

	path string
	mu   sync.Mutex
}

func loadState(path string) *agentState {
	s := &agentState{path: path}
	if raw, err := os.ReadFile(path); err == nil {
		_ = json.Unmarshal(raw, s)
	}
	s.path = path
	return s
}

func (s *agentState) save(rev int, cfg serverCfg) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.AppliedRev = rev
	s.ServerAddr = cfg.Addr
	s.ServerPort = cfg.Port
	s.TLS = cfg.TLS
	s.TokenHash = tokenHash(cfg.Token)
	raw, err := json.MarshalIndent(s, "", "  ")
	if err != nil {
		return err
	}
	return writeAtomic(s.path, raw, 0o600)
}

func (s *agentState) snapshot() (int, serverCfg) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.AppliedRev, serverCfg{Addr: s.ServerAddr, Port: s.ServerPort, TLS: s.TLS, Token: s.TokenHash}
}

func tokenHash(tok string) string {
	sum := sha256.Sum256([]byte(tok))
	return hex.EncodeToString(sum[:8])
}
