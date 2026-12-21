package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os/exec"
	"slices"
	"strconv"
	"strings"
	"sync"
	"time"
)

// HSClient talks to the local Headscale instance through its CLI and the unix
// socket configured for this container. No API key is ever created or stored.
type HSClient struct {
	bin        string
	configPath string
	mu         sync.Mutex // serialises mutating commands and read-modify-write flows
}

func newHSClient(bin, configPath string) *HSClient {
	return &HSClient{bin: bin, configPath: configPath}
}

type hsTime struct {
	Seconds int64 `json:"seconds"`
	Nanos   int32 `json:"nanos"`
}

func (t hsTime) time() time.Time {
	if t.Seconds <= 0 {
		return time.Time{}
	}
	return time.Unix(t.Seconds, int64(t.Nanos))
}

type hsUser struct {
	ID        uint64 `json:"id"`
	Name      string `json:"name"`
	CreatedAt hsTime `json:"created_at"`
}

type hsNode struct {
	ID             uint64   `json:"id"`
	MachineKey     string   `json:"machine_key"`
	NodeKey        string   `json:"node_key"`
	DiscoKey       string   `json:"disco_key"`
	IPAddresses    []string `json:"ip_addresses"`
	Name           string   `json:"name"`
	GivenName      string   `json:"given_name"`
	User           *hsUser  `json:"user"`
	LastSeen       hsTime   `json:"last_seen"`
	Expiry         hsTime   `json:"expiry"`
	CreatedAt      hsTime   `json:"created_at"`
	Online         bool     `json:"online"`
	ApprovedRoutes []string `json:"approved_routes"`
	AvailableRoutes []string `json:"available_routes"`
	SubnetRoutes   []string `json:"subnet_routes"`
	Tags           []string `json:"tags"`
	RegisterMethod int      `json:"register_method"`
}

type hsPreAuthKey struct {
	User       *hsUser  `json:"user"`
	ID         uint64   `json:"id"`
	Key        string   `json:"key"`
	Reusable   bool     `json:"reusable"`
	Ephemeral  bool     `json:"ephemeral"`
	Used       bool     `json:"used"`
	Expiration hsTime   `json:"expiration"`
	CreatedAt  hsTime   `json:"created_at"`
	ACLTags    []string `json:"acl_tags"`
}

func (h *HSClient) run(ctx context.Context, jsonOutput bool, args ...string) ([]byte, error) {
	cctx, cancel := context.WithTimeout(ctx, 20*time.Second)
	defer cancel()
	full := []string{"-c", h.configPath}
	if jsonOutput {
		full = append(full, "-o", "json")
	}
	full = append(full, args...)
	cmd := exec.CommandContext(cctx, h.bin, full...)
	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	err := cmd.Run()
	out := bytes.TrimSpace(stdout.Bytes())
	if err != nil {
		msg := strings.TrimSpace(stderr.String())
		if msg == "" {
			msg = strings.TrimSpace(stdout.String())
		}
		var je struct {
			Error string `json:"error"`
		}
		if json.Unmarshal([]byte(msg), &je) == nil && je.Error != "" {
			msg = je.Error
		}
		msg = strings.TrimSpace(strings.TrimPrefix(msg, "Error:"))
		if msg == "" {
			if cctx.Err() == context.DeadlineExceeded {
				msg = "Headscale 命令超时"
			} else {
				msg = err.Error()
			}
		}
		return nil, errors.New(msg)
	}
	return out, nil
}

func (h *HSClient) CreateUser(ctx context.Context, name string) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	_, err := h.run(ctx, false, "users", "create", name)
	return err
}

func (h *HSClient) ListUsers(ctx context.Context) ([]hsUser, error) {
	out, err := h.run(ctx, true, "users", "list")
	if err != nil {
		return nil, err
	}
	var users []hsUser
	if len(out) == 0 || string(out) == "null" {
		return nil, nil
	}
	if err := json.Unmarshal(out, &users); err != nil {
		return nil, fmt.Errorf("解析 Headscale 用户列表失败: %v", err)
	}
	return users, nil
}

func (h *HSClient) FindUser(ctx context.Context, name string) (*hsUser, error) {
	users, err := h.ListUsers(ctx)
	if err != nil {
		return nil, err
	}
	for i := range users {
		if users[i].Name == name {
			return &users[i], nil
		}
	}
	return nil, errors.New("Headscale 中不存在该用户")
}

// DestroyNetworkUser removes an empty network's Headscale user.
func (h *HSClient) DestroyNetworkUser(ctx context.Context, name string) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	users, err := h.listUsersUnlocked(ctx)
	if err != nil {
		return err
	}
	found := false
	for _, u := range users {
		if u.Name == name {
			found = true
			break
		}
	}
	if !found {
		return nil // already gone
	}
	nodes, err := h.listNodesUnlocked(ctx, name)
	if err != nil {
		return err
	}
	if len(nodes) > 0 {
		return errors.New("网络内还有设备，不能删除")
	}
	if _, err := h.run(ctx, false, "users", "destroy", "--name", name, "--force"); err != nil {
		return err
	}
	return nil
}

func (h *HSClient) listUsersUnlocked(ctx context.Context) ([]hsUser, error) {
	out, err := h.run(ctx, true, "users", "list")
	if err != nil {
		return nil, err
	}
	var users []hsUser
	if len(out) == 0 || string(out) == "null" {
		return nil, nil
	}
	if err := json.Unmarshal(out, &users); err != nil {
		return nil, fmt.Errorf("解析 Headscale 用户列表失败: %v", err)
	}
	return users, nil
}

func (h *HSClient) ListNodes(ctx context.Context, user string) ([]hsNode, error) {
	return h.listNodesUnlocked(ctx, user)
}

func (h *HSClient) listNodesUnlocked(ctx context.Context, user string) ([]hsNode, error) {
	args := []string{"nodes", "list"}
	if user != "" {
		args = append(args, "-u", user)
	}
	out, err := h.run(ctx, true, args...)
	if err != nil {
		return nil, err
	}
	var nodes []hsNode
	if len(out) == 0 || string(out) == "null" {
		return nil, nil
	}
	if err := json.Unmarshal(out, &nodes); err != nil {
		return nil, fmt.Errorf("解析 Headscale 设备列表失败: %v", err)
	}
	if user != "" {
		filtered := nodes[:0]
		for _, n := range nodes {
			if n.User != nil && n.User.Name == user {
				filtered = append(filtered, n)
			}
		}
		nodes = filtered
	}
	return nodes, nil
}

func (h *HSClient) ListPreAuthKeys(ctx context.Context) ([]hsPreAuthKey, error) {
	return h.listPreAuthKeysUnlocked(ctx)
}

func (h *HSClient) listPreAuthKeysUnlocked(ctx context.Context) ([]hsPreAuthKey, error) {
	out, err := h.run(ctx, true, "preauthkeys", "list")
	if err != nil {
		return nil, err
	}
	var keys []hsPreAuthKey
	if len(out) == 0 || string(out) == "null" {
		return nil, nil
	}
	if err := json.Unmarshal(out, &keys); err != nil {
		return nil, fmt.Errorf("解析 Headscale 预授权 Key 列表失败: %v", err)
	}
	return keys, nil
}

// preAuthKeyActive mirrors the panel's display rule: a key is usable unless it
// has expired or it is a one-time key that has already been consumed.
func preAuthKeyActive(k hsPreAuthKey, now time.Time) bool {
	if exp := k.Expiration.time(); !exp.IsZero() && !now.Before(exp) {
		return false
	}
	if !k.Reusable && k.Used {
		return false
	}
	return true
}

// DeleteKey removes an already inactive preauth key that belongs to hsUser.
// Active keys must be expired first so a single click cannot revoke a key that
// is still in use.
func (h *HSClient) DeleteKey(ctx context.Context, hsUser string, keyID uint64) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	keys, err := h.listPreAuthKeysUnlocked(ctx)
	if err != nil {
		return err
	}
	var target *hsPreAuthKey
	for i := range keys {
		if keys[i].ID == keyID {
			if keys[i].User == nil || keys[i].User.Name != hsUser {
				return errors.New("预授权 Key 不存在或不属于该网络")
			}
			target = &keys[i]
			break
		}
	}
	if target == nil {
		return errors.New("预授权 Key 不存在或不属于该网络")
	}
	if preAuthKeyActive(*target, time.Now()) {
		return errors.New("该预授权 Key 仍可用，请先作废再删除")
	}
	_, err = h.run(ctx, false, "--force", "preauthkeys", "delete", "-i", strconv.FormatUint(keyID, 10))
	return err
}

// DeleteInactiveKeys deletes every used/expired key belonging to hsUser.
// It returns how many keys were removed even when a later deletion fails.
func (h *HSClient) DeleteInactiveKeys(ctx context.Context, hsUser string) (int, error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	keys, err := h.listPreAuthKeysUnlocked(ctx)
	if err != nil {
		return 0, err
	}
	now := time.Now()
	deleted := 0
	for _, k := range keys {
		if k.User == nil || k.User.Name != hsUser {
			continue
		}
		if preAuthKeyActive(k, now) {
			continue
		}
		if _, err := h.run(ctx, false, "--force", "preauthkeys", "delete", "-i", strconv.FormatUint(k.ID, 10)); err != nil {
			return deleted, fmt.Errorf("#%d: %v", k.ID, err)
		}
		deleted++
	}
	return deleted, nil
}

func (h *HSClient) CreatePreAuthKey(ctx context.Context, userID uint64, reusable, ephemeral bool, expiration string) (*hsPreAuthKey, error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	args := []string{"preauthkeys", "create", "-u", strconv.FormatUint(userID, 10), "-e", expiration}
	if reusable {
		args = append(args, "--reusable")
	}
	if ephemeral {
		args = append(args, "--ephemeral")
	}
	out, err := h.run(ctx, true, args...)
	if err != nil {
		return nil, err
	}
	var key hsPreAuthKey
	if err := json.Unmarshal(out, &key); err != nil {
		return nil, fmt.Errorf("解析新生成的预授权 Key 失败: %v", err)
	}
	if key.Key == "" {
		return nil, errors.New("Headscale 未返回预授权 Key 明文")
	}
	return &key, nil
}

func (h *HSClient) ExpireKey(ctx context.Context, hsUser string, keyID uint64) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	keys, err := h.listPreAuthKeysUnlocked(ctx)
	if err != nil {
		return err
	}
	found := false
	for _, k := range keys {
		if k.ID == keyID && k.User != nil && k.User.Name == hsUser {
			found = true
			break
		}
	}
	if !found {
		return errors.New("预授权 Key 不存在或不属于该网络")
	}
	_, err = h.run(ctx, false, "preauthkeys", "expire", "-i", strconv.FormatUint(keyID, 10))
	return err
}

// SetRoute toggles one advertised/approved subnet route for a node that must
// belong to hsUser. Headscale's approve-routes sets the full approved list, so
// the read-modify-write happens under h.mu.
func (h *HSClient) SetRoute(ctx context.Context, hsUser string, nodeID uint64, route string, enable bool) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	nodes, err := h.listNodesUnlocked(ctx, hsUser)
	if err != nil {
		return err
	}
	var node *hsNode
	for i := range nodes {
		if nodes[i].ID == nodeID {
			node = &nodes[i]
			break
		}
	}
	if node == nil {
		return errors.New("设备不存在或不属于该网络")
	}
	known := slices.Contains(node.ApprovedRoutes, route) || slices.Contains(node.AvailableRoutes, route) || slices.Contains(node.SubnetRoutes, route)
	if !known {
		return errors.New("该设备未公布此路由")
	}
	approved := append([]string(nil), node.ApprovedRoutes...)
	if enable {
		if !slices.Contains(approved, route) {
			approved = append(approved, route)
		}
	} else {
		filtered := approved[:0]
		for _, r := range approved {
			if r != route {
				filtered = append(filtered, r)
			}
		}
		approved = filtered
	}
	slices.Sort(approved)
	approved = slices.Compact(approved)
	_, err = h.run(ctx, false, "nodes", "approve-routes", "-i", strconv.FormatUint(nodeID, 10), "-r", strings.Join(approved, ","))
	return err
}

func (h *HSClient) RemoveNode(ctx context.Context, hsUser string, nodeID uint64) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	nodes, err := h.listNodesUnlocked(ctx, hsUser)
	if err != nil {
		return err
	}
	found := false
	for _, n := range nodes {
		if n.ID == nodeID {
			found = true
			break
		}
	}
	if !found {
		return errors.New("设备不存在或不属于该网络")
	}
	_, err = h.run(ctx, false, "nodes", "delete", "-i", strconv.FormatUint(nodeID, 10), "--force")
	return err
}

func (h *HSClient) AuthRegister(ctx context.Context, authID, hsUser string) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	_, err := h.run(ctx, false, "auth", "register", "--auth-id", authID, "--user", hsUser)
	return err
}

func (h *HSClient) AuthReject(ctx context.Context, authID string) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	_, err := h.run(ctx, false, "auth", "reject", "--auth-id", authID)
	return err
}