package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

// emptyRepoCandidate 描述一个 0 tag 仓库及其数据目录是否真的为空。
// 只有 0 tag 且 _manifests 下没有任何文件时才允许整目录删除，避免误删
// 只删了 tag、但仍保留 untagged manifest 的镜像。
type emptyRepoCandidate struct {
	Name          string `json:"name"`
	TagCount      int    `json:"tag_count"`
	ManifestFiles int    `json:"manifest_files"`
	UploadFiles   int    `json:"upload_files"`
	DirBytes      int64  `json:"dir_bytes"`
	Deletable     bool   `json:"deletable"`
	Reason        string `json:"reason,omitempty"`
}

type repoCleanupResult struct {
	Repo          string `json:"repo"`
	Action        string `json:"action"` // deleted | would_delete | skipped | not_found | error
	Message       string `json:"message,omitempty"`
	FreedBytes    int64  `json:"freed_bytes,omitempty"`
	ManifestFiles int    `json:"manifest_files,omitempty"`
}

type repoCleanupResponse struct {
	DryRun           bool                `json:"dry_run"`
	Results          []repoCleanupResult `json:"results"`
	Deleted          int                 `json:"deleted"`
	Skipped          int                 `json:"skipped"`
	FreedBytes       int64               `json:"freed_bytes"`
	ReadonlyRestored bool                `json:"readonly_restored"`
}

func (a *App) repoStorageDir(name string) (string, error) {
	if name == "" {
		return "", errors.New("空仓库名")
	}
	if strings.ContainsAny(name, "\\\x00") || strings.HasPrefix(name, "/") {
		return "", fmt.Errorf("非法仓库名: %q", name)
	}
	for _, seg := range strings.Split(name, "/") {
		if seg == "" || seg == "." || seg == ".." {
			return "", fmt.Errorf("非法仓库名: %q", name)
		}
	}
	root := filepath.Join(a.cfg.StorageDir, "docker", "registry", "v2", "repositories")
	dir := filepath.Join(root, filepath.FromSlash(name))
	rel, err := filepath.Rel(root, dir)
	if err != nil || rel == ".." || strings.HasPrefix(rel, ".."+string(os.PathSeparator)) || filepath.IsAbs(rel) {
		return "", fmt.Errorf("仓库路径越界: %q", name)
	}
	return dir, nil
}

func inspectRepoStorage(dir string) (manifestFiles, uploadFiles int, dirBytes int64, exists bool, err error) {
	fi, err := os.Stat(dir)
	if errors.Is(err, os.ErrNotExist) {
		return 0, 0, 0, false, nil
	}
	if err != nil {
		return 0, 0, 0, false, err
	}
	if !fi.IsDir() {
		return 0, 0, 0, false, fmt.Errorf("不是目录: %s", dir)
	}
	exists = true
	err = filepath.WalkDir(dir, func(p string, d fs.DirEntry, walkErr error) error {
		if walkErr != nil {
			return walkErr
		}
		if d.IsDir() {
			return nil
		}
		if info, e := d.Info(); e == nil {
			dirBytes += info.Size()
		}
		rel, e := filepath.Rel(dir, p)
		if e != nil {
			return e
		}
		rel = filepath.ToSlash(rel)
		if strings.HasPrefix(rel, "_manifests/") {
			manifestFiles++
		}
		if strings.HasPrefix(rel, "_uploads/") {
			uploadFiles++
		}
		return nil
	})
	return
}

func (a *App) listEmptyRepoCandidates(ctx context.Context) ([]emptyRepoCandidate, error) {
	idx, err := a.idx.Get()
	if err != nil {
		return nil, err
	}
	out := []emptyRepoCandidate{}
	for _, ri := range idx.Repos {
		if ri.TagCount != 0 {
			continue
		}
		c := emptyRepoCandidate{Name: ri.Name, TagCount: 0}
		dir, derr := a.repoStorageDir(ri.Name)
		if derr != nil {
			c.Reason = derr.Error()
			out = append(out, c)
			continue
		}
		mf, uf, bytes, exists, ierr := inspectRepoStorage(dir)
		if ierr != nil {
			c.Reason = "读取仓库目录失败: " + ierr.Error()
			out = append(out, c)
			continue
		}
		c.ManifestFiles = mf
		c.UploadFiles = uf
		c.DirBytes = bytes
		switch {
		case !exists:
			c.Reason = "数据目录不存在"
		case mf > 0:
			c.Reason = fmt.Sprintf("含 %d 个未打 tag 的 manifest 文件（先删 manifest 或跑 GC --delete-untagged）", mf)
		default:
			c.Deletable = true
		}
		out = append(out, c)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Name < out[j].Name })
	return out, nil
}

func (a *App) enterRegistryReadonly() error {
	old := a.reg.switchTo(a.cfg.ConfigRO)
	if err := a.reg.waitSwitch(old, 20*time.Second); err != nil {
		return fmt.Errorf("切只读失败: %w", err)
	}
	if err := waitRegistryReady(a, 20*time.Second); err != nil {
		return fmt.Errorf("切只读后 registry 未就绪: %w", err)
	}
	return nil
}

func (a *App) restoreRegistryWritable() error {
	old := a.reg.switchTo(a.cfg.ConfigRW)
	if err := a.reg.waitSwitch(old, 20*time.Second); err != nil {
		return fmt.Errorf("恢复可写失败: %w", err)
	}
	if err := waitRegistryReady(a, 20*time.Second); err != nil {
		return fmt.Errorf("恢复可写后 registry 未就绪: %w", err)
	}
	return nil
}

// cleanupEmptyRepos 是空仓库清理的核心：只删除 0 tag 且 _manifests 下没有文件的目录。
// names 为空表示清理索引中所有 0 tag 仓库。调用方必须已持有 a.opMu（dry_run 也建议持有）。
func (a *App) cleanupEmptyRepos(ctx context.Context, names []string, dryRun bool) (resp repoCleanupResponse, err error) {
	resp = repoCleanupResponse{DryRun: dryRun, Results: []repoCleanupResult{}, ReadonlyRestored: true}
	if len(names) == 0 {
		idx, ierr := a.idx.Get()
		if ierr != nil {
			return resp, ierr
		}
		for _, ri := range idx.Repos {
			if ri.TagCount == 0 {
				names = append(names, ri.Name)
			}
		}
	}
	// 去重并保持顺序
	seen := map[string]bool{}
	uniq := make([]string, 0, len(names))
	for _, n := range names {
		n = strings.TrimSpace(n)
		if n == "" || seen[n] {
			continue
		}
		seen[n] = true
		uniq = append(uniq, n)
	}
	names = uniq
	if len(names) == 0 {
		return resp, nil
	}

	if !dryRun {
		if e := a.enterRegistryReadonly(); e != nil {
			_ = a.restoreRegistryWritable()
			return resp, e
		}
		defer func() {
			if rerr := a.restoreRegistryWritable(); rerr != nil {
				resp.ReadonlyRestored = false
				if err == nil {
					err = rerr
				} else {
					err = fmt.Errorf("%v；且 %v", err, rerr)
				}
			}
			a.idx.Invalidate()
			a.gc.storageInvalidate()
		}()
	}

	catalog, cerr := a.listRepos(ctx)
	catalogSet := map[string]bool{}
	for _, n := range catalog {
		catalogSet[n] = true
	}
	for _, name := range names {
		res := repoCleanupResult{Repo: name}
		if cerr != nil {
			res.Action = "error"
			res.Message = "读取 registry catalog 失败: " + cerr.Error()
			resp.Results = append(resp.Results, res)
			continue
		}
		if !catalogSet[name] {
			res.Action = "not_found"
			res.Message = "registry catalog 中没有这个仓库"
			resp.Results = append(resp.Results, res)
			continue
		}
		tags, terr := a.listTags(ctx, name)
		if terr != nil {
			res.Action = "error"
			res.Message = "读取 tag 失败: " + terr.Error()
			resp.Results = append(resp.Results, res)
			continue
		}
		if len(tags) > 0 {
			res.Action = "skipped"
			res.Message = fmt.Sprintf("仓库仍有 %d 个 tag，拒绝删除", len(tags))
			resp.Skipped++
			resp.Results = append(resp.Results, res)
			continue
		}
		dir, derr := a.repoStorageDir(name)
		if derr != nil {
			res.Action = "error"
			res.Message = derr.Error()
			resp.Results = append(resp.Results, res)
			continue
		}
		mf, uf, bytes, exists, ierr := inspectRepoStorage(dir)
		if ierr != nil {
			res.Action = "error"
			res.Message = "检查目录失败: " + ierr.Error()
			resp.Results = append(resp.Results, res)
			continue
		}
		res.ManifestFiles = mf
		if !exists {
			res.Action = "not_found"
			res.Message = "仓库数据目录不存在"
			resp.Results = append(resp.Results, res)
			continue
		}
		if mf > 0 {
			res.Action = "skipped"
			res.Message = fmt.Sprintf("含 %d 个未打 tag 的 manifest 文件，拒绝删除", mf)
			resp.Skipped++
			resp.Results = append(resp.Results, res)
			continue
		}
		if dryRun {
			res.Action = "would_delete"
			res.Message = fmt.Sprintf("可删除空目录（%d 个文件，%d 字节，其中 _uploads 文件 %d 个）", mf+uf, bytes, uf)
			res.FreedBytes = bytes
			resp.Results = append(resp.Results, res)
			continue
		}
		if rerr := os.RemoveAll(dir); rerr != nil {
			res.Action = "error"
			res.Message = "删除失败: " + rerr.Error()
			resp.Results = append(resp.Results, res)
			continue
		}
		if _, statErr := os.Stat(dir); !errors.Is(statErr, os.ErrNotExist) {
			res.Action = "error"
			res.Message = "删除后目录仍存在"
			resp.Results = append(resp.Results, res)
			continue
		}
		res.Action = "deleted"
		res.Message = "已删除空仓库目录"
		res.FreedBytes = bytes
		resp.Deleted++
		resp.FreedBytes += bytes
		resp.Results = append(resp.Results, res)
	}
	return resp, nil
}

func (a *App) handleEmptyRepos(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	items, err := a.listEmptyRepoCandidates(r.Context())
	if err != nil {
		errJSON(w, http.StatusBadGateway, "registry_error", "扫描 registry 失败: "+err.Error(), nil)
		return
	}
	deletable := 0
	for _, it := range items {
		if it.Deletable {
			deletable++
		}
	}
	okJSON(w, http.StatusOK, map[string]any{
		"repos":     items,
		"total":     len(items),
		"deletable": deletable,
	})
}

func (a *App) handleCleanupEmptyRepos(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	if a.gc.Running() {
		errJSON(w, http.StatusConflict, "conflict", "垃圾回收正在运行，请等它结束后再清理空仓库", nil)
		return
	}
	a.opMu.Lock()
	defer a.opMu.Unlock()
	if a.gc.Running() {
		errJSON(w, http.StatusConflict, "conflict", "垃圾回收正在运行，请等它结束后再清理空仓库", nil)
		return
	}
	var req struct {
		Names  []string `json:"names"`
		DryRun bool     `json:"dry_run"`
	}
	if r.Body != nil {
		if err := json.NewDecoder(io.LimitReader(r.Body, 1<<20)).Decode(&req); err != nil && !errors.Is(err, io.EOF) {
			errJSON(w, http.StatusBadRequest, "bad_request", "请求 JSON 解析失败: "+err.Error(), nil)
			return
		}
	}
	resp, err := a.cleanupEmptyRepos(r.Context(), req.Names, req.DryRun)
	if err != nil {
		errJSON(w, http.StatusInternalServerError, "cleanup_error", err.Error(), resp)
		return
	}
	if !req.DryRun {
		a.audit(ctx, r, "cleanup_empty_repos", "ok", fmt.Sprintf("deleted=%d skipped=%d freed=%dB", resp.Deleted, resp.Skipped, resp.FreedBytes))
	}
	okJSON(w, http.StatusOK, resp)
}

func (a *App) handleDeleteEmptyRepo(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	name := strings.Trim(r.PathValue("name"), "/")
	if name == "" {
		errJSON(w, http.StatusBadRequest, "bad_request", "缺少仓库名", nil)
		return
	}
	if a.gc.Running() {
		errJSON(w, http.StatusConflict, "conflict", "垃圾回收正在运行，请等它结束后再删除空仓库", nil)
		return
	}
	a.opMu.Lock()
	defer a.opMu.Unlock()
	if a.gc.Running() {
		errJSON(w, http.StatusConflict, "conflict", "垃圾回收正在运行，请等它结束后再删除空仓库", nil)
		return
	}
	resp, err := a.cleanupEmptyRepos(r.Context(), []string{name}, false)
	if err != nil {
		errJSON(w, http.StatusInternalServerError, "cleanup_error", err.Error(), resp)
		return
	}
	if len(resp.Results) == 0 {
		errJSON(w, http.StatusNotFound, "not_found", "仓库不存在: "+name, nil)
		return
	}
	res := resp.Results[0]
	switch res.Action {
	case "deleted":
		a.audit(ctx, r, "delete_empty_repo", "ok", fmt.Sprintf("%s freed=%dB", name, res.FreedBytes))
		okJSON(w, http.StatusOK, res)
	case "not_found":
		errJSON(w, http.StatusNotFound, "not_found", res.Message, res)
	case "skipped":
		errJSON(w, http.StatusConflict, "not_empty", res.Message, res)
	default:
		errJSON(w, http.StatusInternalServerError, "cleanup_error", res.Message, res)
	}
}