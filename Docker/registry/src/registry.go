package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"net/url"
	"sort"
	"strings"
	"sync"
	"time"
)

const manifestAccept = "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json"

func (a *App) regCall(ctx context.Context, method, repo, path string, headers map[string]string, body []byte) (int, http.Header, []byte, error) {
	var rd io.Reader
	if body != nil {
		rd = bytes.NewReader(body)
	}
	req, err := http.NewRequestWithContext(ctx, method, a.cfg.RegistryURL+path, rd)
	if err != nil {
		return 0, nil, nil, err
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	if a.signer != nil {
		access := []Access{{Type: "registry", Name: "catalog", Actions: []string{"*"}}}
		if repo != "" {
			access = append(access, Access{Type: "repository", Name: repo, Actions: []string{"pull", "push", "delete"}})
		}
		req.Header.Set("Authorization", "Bearer "+a.signer.Mint("registry-admin", access, 120*time.Second))
	}
	resp, err := a.client.Do(req)
	if err != nil {
		return 0, nil, nil, err
	}
	defer resp.Body.Close()
	b, err := io.ReadAll(resp.Body)
	if err != nil {
		return resp.StatusCode, resp.Header, nil, err
	}
	return resp.StatusCode, resp.Header, b, nil
}

func respSnippet(b []byte) string {
	s := strings.TrimSpace(string(b))
	if len(s) > 300 {
		s = s[:300] + "…"
	}
	return s
}

func nextLink(hdr http.Header) string {
	for _, l := range hdr.Values("Link") {
		if !strings.Contains(l, "next") {
			continue
		}
		i := strings.Index(l, "<")
		j := strings.Index(l, ">")
		if i >= 0 && j > i {
			pu, err := url.Parse(l[i+1 : j])
			if err == nil {
				if pu.RawQuery != "" {
					return pu.Path + "?" + pu.RawQuery
				}
				return pu.Path
			}
		}
	}
	return ""
}

func (a *App) listRepos(ctx context.Context) ([]string, error) {
	var out []string
	path := "/v2/_catalog?n=1000"
	for path != "" {
		code, hdr, body, err := a.regCall(ctx, "GET", "", path, nil, nil)
		if err != nil {
			return nil, err
		}
		if code != http.StatusOK {
			return nil, fmt.Errorf("catalog: HTTP %d %s", code, respSnippet(body))
		}
		var res struct {
			Repositories []string `json:"repositories"`
		}
		if err := json.Unmarshal(body, &res); err != nil {
			return nil, err
		}
		out = append(out, res.Repositories...)
		path = nextLink(hdr)
	}
	sort.Strings(out)
	return out, nil
}

func (a *App) listTags(ctx context.Context, repo string) ([]string, error) {
	var out []string
	path := "/v2/" + repo + "/tags/list?n=1000"
	for path != "" {
		code, hdr, body, err := a.regCall(ctx, "GET", repo, path, nil, nil)
		if err != nil {
			return nil, err
		}
		if code == http.StatusNotFound {
			return []string{}, nil
		}
		if code != http.StatusOK {
			return nil, fmt.Errorf("tags %s: HTTP %d %s", repo, code, respSnippet(body))
		}
		var res struct {
			Tags []string `json:"tags"`
		}
		if err := json.Unmarshal(body, &res); err != nil {
			return nil, err
		}
		out = append(out, res.Tags...)
		path = nextLink(hdr)
	}
	sort.Strings(out)
	return out, nil
}

func (a *App) headManifest(ctx context.Context, repo, ref string) (string, error) {
	code, hdr, body, err := a.regCall(ctx, "HEAD", repo, "/v2/"+repo+"/manifests/"+url.PathEscape(ref), map[string]string{"Accept": manifestAccept}, nil)
	if err != nil {
		return "", err
	}
	if code != http.StatusOK {
		return "", fmt.Errorf("manifest %s:%s -> HTTP %d %s", repo, ref, code, respSnippet(body))
	}
	d := hdr.Get("Docker-Content-Digest")
	if d == "" {
		return "", errors.New("响应缺少 Docker-Content-Digest")
	}
	return d, nil
}

type manifestBlob struct {
	Body        []byte
	ContentType string
	Digest      string
}

func (a *App) getManifest(ctx context.Context, repo, ref string) (*manifestBlob, error) {
	code, hdr, body, err := a.regCall(ctx, "GET", repo, "/v2/"+repo+"/manifests/"+url.PathEscape(ref), map[string]string{"Accept": manifestAccept}, nil)
	if err != nil {
		return nil, err
	}
	if code != http.StatusOK {
		return nil, fmt.Errorf("manifest %s:%s -> HTTP %d %s", repo, ref, code, respSnippet(body))
	}
	ct := hdr.Get("Content-Type")
	if i := strings.Index(ct, ";"); i > 0 {
		ct = strings.TrimSpace(ct[:i])
	}
	return &manifestBlob{Body: body, ContentType: ct, Digest: hdr.Get("Docker-Content-Digest")}, nil
}

func (a *App) putManifest(ctx context.Context, repo, ref string, body []byte, contentType string) error {
	code, _, respBody, err := a.regCall(ctx, "PUT", repo, "/v2/"+repo+"/manifests/"+url.PathEscape(ref), map[string]string{"Content-Type": contentType}, body)
	if err != nil {
		return err
	}
	if code != http.StatusCreated && code != http.StatusOK {
		return fmt.Errorf("PUT manifest %s:%s -> HTTP %d %s", repo, ref, code, respSnippet(respBody))
	}
	return nil
}

func (a *App) deleteManifest(ctx context.Context, repo, digest string) error {
	code, _, respBody, err := a.regCall(ctx, "DELETE", repo, "/v2/"+repo+"/manifests/"+url.PathEscape(digest), nil, nil)
	if err != nil {
		return err
	}
	if code != http.StatusAccepted && code != http.StatusOK {
		return fmt.Errorf("DELETE manifest %s@%s -> HTTP %d %s", repo, digest, code, respSnippet(respBody))
	}
	return nil
}

// ---------- 索引 ----------

type PlatformInfo struct {
	OS           string `json:"os,omitempty"`
	Architecture string `json:"architecture,omitempty"`
	Variant      string `json:"variant,omitempty"`
	Digest       string `json:"digest,omitempty"`
	Size         int64  `json:"size,omitempty"`
}

// ImageConfigInfo 是从镜像 config blob 里解析出来的只读元数据，用来给裸仓库/项目页自动展示信息。
type ImageConfigInfo struct {
	Created      string   `json:"created,omitempty"`
	Architecture string   `json:"architecture,omitempty"`
	OS           string   `json:"os,omitempty"`
	Variant      string   `json:"variant,omitempty"`
	ExposedPorts []string `json:"exposed_ports,omitempty"`
	Env          []string `json:"env,omitempty"`
	Entrypoint   []string `json:"entrypoint,omitempty"`
	Cmd          []string `json:"cmd,omitempty"`
	WorkingDir   string   `json:"working_dir,omitempty"`
	User         string   `json:"user,omitempty"`
}

type TagInfo struct {
	Tag        string           `json:"tag"`
	Digest     string           `json:"digest"`
	MediaType  string           `json:"media_type,omitempty"`
	Size       int64            `json:"size"`
	Layers     int              `json:"layers"`
	ChildCount int              `json:"child_count,omitempty"`
	SharedWith []string         `json:"shared_with,omitempty"`
	Created    string           `json:"created,omitempty"`
	Platforms  []PlatformInfo   `json:"platforms,omitempty"`
	Archs      []string         `json:"archs,omitempty"`
	Image      *ImageConfigInfo `json:"image,omitempty"`
}

type RepoInfo struct {
	Name     string `json:"name"`
	TagCount int    `json:"tag_count"`
	Size     int64  `json:"size"`
}

type Index struct {
	BuiltAt   time.Time
	Repos     []RepoInfo
	Tags      map[string][]TagInfo
	BlobRefs  map[string]map[string]struct{}
	BlobSizes map[string]int64
	TotalTags int
}

type descriptor struct {
	MediaType string `json:"mediaType"`
	Digest    string `json:"digest"`
	Size      int64  `json:"size"`
	Platform  *struct {
		Architecture string `json:"architecture"`
		OS           string `json:"os"`
		Variant      string `json:"variant"`
	} `json:"platform,omitempty"`
}

type rawManifest struct {
	SchemaVersion int          `json:"schemaVersion"`
	MediaType     string       `json:"mediaType"`
	Config        *descriptor  `json:"config"`
	Layers        []descriptor `json:"layers"`
	Manifests     []descriptor `json:"manifests"`
}

type digestTree struct {
	Digest     string
	Size       int64
	Blobs      map[string]int64
	Layers     int
	ChildCount int
	MediaType  string
	Created    string
	Platforms  []PlatformInfo
	Image      *ImageConfigInfo
}

func (a *App) configInfo(ctx context.Context, repo, digest string) *ImageConfigInfo {
	a.createdMu.Lock()
	if v, ok := a.createdCache[digest]; ok {
		a.createdMu.Unlock()
		return v
	}
	a.createdMu.Unlock()
	info := &ImageConfigInfo{}
	code, _, body, err := a.regCall(ctx, "GET", repo, "/v2/"+repo+"/blobs/"+digest, nil, nil)
	if err == nil && code == http.StatusOK {
		var c struct {
			Created      string `json:"created"`
			Architecture string `json:"architecture"`
			OS           string `json:"os"`
			Variant      string `json:"variant"`
			Config       struct {
				ExposedPorts map[string]json.RawMessage `json:"ExposedPorts"`
				Env          []string                   `json:"Env"`
				Entrypoint   []string                   `json:"Entrypoint"`
				Cmd          []string                   `json:"Cmd"`
				WorkingDir   string                     `json:"WorkingDir"`
				User         string                     `json:"User"`
			} `json:"config"`
		}
		if json.Unmarshal(body, &c) == nil {
			info.Created = c.Created
			info.Architecture = c.Architecture
			info.OS = c.OS
			info.Variant = c.Variant
			info.WorkingDir = c.Config.WorkingDir
			info.User = c.Config.User
			info.Env = c.Config.Env
			info.Entrypoint = c.Config.Entrypoint
			info.Cmd = c.Config.Cmd
			if len(c.Config.ExposedPorts) > 0 {
				ports := make([]string, 0, len(c.Config.ExposedPorts))
				for p := range c.Config.ExposedPorts {
					ports = append(ports, p)
				}
				sort.Strings(ports)
				info.ExposedPorts = ports
			}
		}
	}
	a.createdMu.Lock()
	a.createdCache[digest] = info
	a.createdMu.Unlock()
	return info
}

func (a *App) configCreated(ctx context.Context, repo, digest string) string {
	if info := a.configInfo(ctx, repo, digest); info != nil {
		return info.Created
	}
	return ""
}

func platformKey(p PlatformInfo) string {
	osName := p.OS
	if osName == "" {
		osName = "linux"
	}
	arch := p.Architecture
	if arch == "" {
		arch = "unknown"
	}
	if p.Variant != "" {
		return osName + "/" + arch + "/" + p.Variant
	}
	return osName + "/" + arch
}

func archsOfPlatforms(plats []PlatformInfo) []string {
	set := map[string]bool{}
	for _, p := range plats {
		if p.Architecture != "" {
			set[p.Architecture] = true
		}
	}
	out := make([]string, 0, len(set))
	for k := range set {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

func (a *App) fetchTree(ctx context.Context, repo, digest string) (*digestTree, error) {
	tr := &digestTree{Digest: digest, Blobs: map[string]int64{}}
	top, err := a.getManifest(ctx, repo, digest)
	if err != nil {
		return nil, err
	}
	var m rawManifest
	if err := json.Unmarshal(top.Body, &m); err != nil {
		return nil, fmt.Errorf("解析 manifest 失败: %w", err)
	}
	tr.MediaType = m.MediaType
	if tr.MediaType == "" {
		tr.MediaType = top.ContentType
	}
	tr.Blobs[digest] = int64(len(top.Body))
	add := func(d descriptor) {
		if d.Digest != "" {
			tr.Blobs[d.Digest] = d.Size
		}
	}
	configDigest := ""
	if len(m.Manifests) > 0 {
		tr.ChildCount = len(m.Manifests)
		for i, cm := range m.Manifests {
			add(cm)
			child, err := a.getManifest(ctx, repo, cm.Digest)
			if err != nil {
				return nil, fmt.Errorf("子 manifest %s: %w", cm.Digest, err)
			}
			var c rawManifest
			if err := json.Unmarshal(child.Body, &c); err != nil {
				return nil, err
			}
			tr.Blobs[cm.Digest] = int64(len(child.Body))
			pf := PlatformInfo{Digest: cm.Digest, Size: int64(len(child.Body))}
			if cm.Platform != nil {
				pf.OS, pf.Architecture, pf.Variant = cm.Platform.OS, cm.Platform.Architecture, cm.Platform.Variant
			}
			var cfg *ImageConfigInfo
			if c.Config != nil {
				add(*c.Config)
				cfg = a.configInfo(ctx, repo, c.Config.Digest)
				if pf.OS == "" && pf.Architecture == "" {
					pf.OS, pf.Architecture, pf.Variant = cfg.OS, cfg.Architecture, cfg.Variant
				}
				if i == 0 {
					configDigest = c.Config.Digest
					tr.Image = cfg
				}
			}
			tr.Platforms = append(tr.Platforms, pf)
			tr.Layers += len(c.Layers)
			for _, l := range c.Layers {
				add(l)
			}
		}
	} else {
		var cfg *ImageConfigInfo
		if m.Config != nil {
			add(*m.Config)
			configDigest = m.Config.Digest
			cfg = a.configInfo(ctx, repo, m.Config.Digest)
			tr.Image = cfg
		}
		pf := PlatformInfo{Digest: digest, Size: int64(len(top.Body))}
		if cfg != nil {
			pf.OS, pf.Architecture, pf.Variant = cfg.OS, cfg.Architecture, cfg.Variant
		}
		tr.Platforms = []PlatformInfo{pf}
		tr.Layers = len(m.Layers)
		for _, l := range m.Layers {
			add(l)
		}
	}
	for _, sz := range tr.Blobs {
		tr.Size += sz
	}
	if configDigest != "" {
		tr.Created = a.configCreated(ctx, repo, configDigest)
	}
	return tr, nil
}

func (a *App) scanRepo(ctx context.Context, repo string) ([]TagInfo, map[string]*digestTree, map[string]int64, error) {
	tags, err := a.listTags(ctx, repo)
	if err != nil {
		return nil, nil, nil, err
	}
	digestByTag := make(map[string]string, len(tags))
	tagByDigest := map[string][]string{}
	for _, t := range tags {
		d, err := a.headManifest(ctx, repo, t)
		if err != nil {
			return nil, nil, nil, fmt.Errorf("tag %s: %w", t, err)
		}
		digestByTag[t] = d
		tagByDigest[d] = append(tagByDigest[d], t)
	}
	trees := map[string]*digestTree{}
	for d := range tagByDigest {
		tr, err := a.fetchTree(ctx, repo, d)
		if err != nil {
			return nil, nil, nil, fmt.Errorf("digest %s: %w", d, err)
		}
		trees[d] = tr
	}
	infos := []TagInfo{}
	repoBlobs := map[string]int64{}
	for _, t := range tags {
		d := digestByTag[t]
		tr := trees[d]
		shared := []string{}
		for _, o := range tagByDigest[d] {
			if o != t {
				shared = append(shared, o)
			}
		}
		sort.Strings(shared)
		infos = append(infos, TagInfo{
			Tag: t, Digest: d, MediaType: tr.MediaType, Size: tr.Size, Layers: tr.Layers,
			ChildCount: tr.ChildCount, SharedWith: shared, Created: tr.Created,
			Platforms: tr.Platforms, Archs: archsOfPlatforms(tr.Platforms), Image: tr.Image,
		})
		for b, sz := range tr.Blobs {
			repoBlobs[b] = sz
		}
	}
	sort.Slice(infos, func(i, j int) bool { return infos[i].Tag < infos[j].Tag })
	return infos, trees, repoBlobs, nil
}

func (a *App) buildIndex(ctx context.Context) (*Index, error) {
	repos, err := a.listRepos(ctx)
	if err != nil {
		return nil, err
	}
	idx := &Index{BuiltAt: time.Now(), Tags: map[string][]TagInfo{}, BlobRefs: map[string]map[string]struct{}{}, BlobSizes: map[string]int64{}}
	type partial struct {
		repo      string
		infos     []TagInfo
		trees     map[string]*digestTree
		repoBlobs map[string]int64
		err       error
	}
	results := make(chan partial, len(repos))
	sem := make(chan struct{}, 8)
	var wg sync.WaitGroup
	for _, r := range repos {
		wg.Add(1)
		go func(repo string) {
			defer wg.Done()
			sem <- struct{}{}
			defer func() { <-sem }()
			infos, trees, repoBlobs, err := a.scanRepo(ctx, repo)
			results <- partial{repo, infos, trees, repoBlobs, err}
		}(r)
	}
	wg.Wait()
	close(results)
	var firstErr error
	for p := range results {
		if p.err != nil {
			log.Printf("[index] repo %s: %v", p.repo, p.err)
			if firstErr == nil {
				firstErr = fmt.Errorf("repo %s: %w", p.repo, p.err)
			}
			continue
		}
		var size int64
		for _, sz := range p.repoBlobs {
			size += sz
		}
		idx.Repos = append(idx.Repos, RepoInfo{Name: p.repo, TagCount: len(p.infos), Size: size})
		if p.infos == nil {
			p.infos = []TagInfo{}
		}
		idx.Tags[p.repo] = p.infos
		idx.TotalTags += len(p.infos)
		for d, tr := range p.trees {
			key := p.repo + "@" + d
			for b, sz := range tr.Blobs {
				if idx.BlobRefs[b] == nil {
					idx.BlobRefs[b] = map[string]struct{}{}
				}
				idx.BlobRefs[b][key] = struct{}{}
				idx.BlobSizes[b] = sz
			}
		}
	}
	sort.Slice(idx.Repos, func(i, j int) bool { return idx.Repos[i].Name < idx.Repos[j].Name })
	if len(idx.Repos) == 0 && firstErr != nil {
		return nil, firstErr
	}
	if a.disc != nil {
		// 统计可能挂在“没有镜像仓库的纯文档项目”上，清理时也要保留项目名；
		// 只有仍有 tag 的 registry 仓库与项目都不存在的条目才视为孤儿。
		existing := []string{}
		for _, ri := range idx.Repos {
			if len(idx.Tags[ri.Name]) > 0 {
				existing = append(existing, ri.Name)
			}
		}
		existing = append(existing, a.projects.ListNames()...)
		a.disc.Prune(existing)
	}
	return idx, nil
}

type IndexCache struct {
	a   *App
	ttl time.Duration
	mu  sync.Mutex
	idx *Index
	at  time.Time
}

func newIndexCache(a *App, ttl time.Duration) *IndexCache {
	return &IndexCache{a: a, ttl: ttl}
}

func (c *IndexCache) Invalidate() {
	c.mu.Lock()
	c.idx = nil
	c.mu.Unlock()
}

func (c *IndexCache) Get() (*Index, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.idx != nil && time.Since(c.at) < c.ttl {
		return c.idx, nil
	}
	ctx, cancel := context.WithTimeout(context.Background(), 120*time.Second)
	defer cancel()
	idx, err := c.a.buildIndex(ctx)
	if err != nil {
		return nil, err
	}
	c.idx = idx
	c.at = time.Now()
	return idx, nil
}

func (a *App) tagExists(repo, tag string) bool {
	idx, err := a.idx.Get()
	if err != nil {
		return true
	}
	for _, t := range idx.Tags[repo] {
		if t.Tag == tag {
			return true
		}
	}
	return false
}

// ---------- 管理接口 ----------

func (a *App) handleOverview(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	idx, err := a.idx.Get()
	if err != nil {
		errJSON(w, http.StatusBadGateway, "registry_error", "扫描 registry 失败: "+err.Error(), nil)
		return
	}
	free, total := diskStats(a.cfg.StorageDir)
	okJSON(w, http.StatusOK, map[string]any{
		"repos":            len(idx.Repos),
		"tags":             idx.TotalTags,
		"storage_bytes":    a.gc.StorageBytes(),
		"disk_free_bytes":  free,
		"disk_total_bytes": total,
		"min_free_mb":      a.cfg.MinFreeMB,
		"gc":               a.gc.Status(),
		"registry_alive":   a.registryAlive(),
		"build":            map[string]string{"version": buildVersion, "commit": buildCommit, "time": buildTime},
	})
}

func (a *App) handleRepos(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	idx, err := a.idx.Get()
	if err != nil {
		errJSON(w, http.StatusBadGateway, "registry_error", "扫描 registry 失败: "+err.Error(), nil)
		return
	}
	okJSON(w, http.StatusOK, map[string]any{"repos": idx.Repos})
}

func (a *App) handleTags(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	repo := r.URL.Query().Get("repo")
	if repo == "" {
		errJSON(w, http.StatusBadRequest, "bad_request", "缺少 repo 参数", nil)
		return
	}
	idx, err := a.idx.Get()
	if err != nil {
		errJSON(w, http.StatusBadGateway, "registry_error", "扫描 registry 失败: "+err.Error(), nil)
		return
	}
	tags, ok := idx.Tags[repo]
	if !ok {
		errJSON(w, http.StatusNotFound, "not_found", "仓库不存在: "+repo, nil)
		return
	}
	if tags == nil {
		tags = []TagInfo{}
	}
	okJSON(w, http.StatusOK, map[string]any{"repo": repo, "tags": tags})
}

func (a *App) handleGC(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	switch r.Method {
	case http.MethodGet:
		okJSON(w, http.StatusOK, a.gc.Status())
	case http.MethodPost:
		var req struct {
			DeleteUntagged bool `json:"delete_untagged"`
		}
		if r.Body != nil {
			_ = json.NewDecoder(io.LimitReader(r.Body, 4096)).Decode(&req)
		}
		if !a.gc.Start(req.DeleteUntagged) {
			errJSON(w, http.StatusConflict, "conflict", "垃圾回收已在进行中", nil)
			return
		}
		a.audit(ctx, r, "gc_start", "ok", fmt.Sprintf("delete_untagged=%v", req.DeleteUntagged))
		okJSON(w, http.StatusAccepted, map[string]any{"started": true})
	default:
		errJSON(w, http.StatusMethodNotAllowed, "bad_request", "method not allowed", nil)
	}
}

// ---------- 删除 ----------

type deleteItem struct {
	Repo string   `json:"repo"`
	Tags []string `json:"tags"`
}

type deleteRequest struct {
	Items          []deleteItem `json:"items"`
	DryRun         bool         `json:"dry_run"`
	GC             bool         `json:"gc"`
	DeleteUntagged bool         `json:"delete_untagged"`
}

type deleteResult struct {
	Repo          string   `json:"repo"`
	Tag           string   `json:"tag"`
	Digest        string   `json:"digest,omitempty"`
	Action        string   `json:"action"` // untag | delete_manifest | untagged | deleted_manifest | not_found | error
	Message       string   `json:"message,omitempty"`
	RemainingTags []string `json:"remaining_tags,omitempty"`
}

type deleteResponse struct {
	DryRun             bool           `json:"dry_run"`
	Results            []deleteResult `json:"results"`
	EstimateFreedBytes int64          `json:"estimate_freed_bytes"`
	GCStarted          bool           `json:"gc_started"`
	Message            string         `json:"message,omitempty"`
}

func diffTags(all, sel []string) []string {
	s := map[string]bool{}
	for _, t := range sel {
		s[t] = true
	}
	out := []string{}
	for _, t := range all {
		if !s[t] {
			out = append(out, t)
		}
	}
	sort.Strings(out)
	return out
}

func (a *App) handleDelete(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	if a.gc.Running() {
		errJSON(w, http.StatusConflict, "readonly", "垃圾回收进行中（registry 只读窗口），请稍后再试", nil)
		return
	}
	var req deleteRequest
	if err := json.NewDecoder(io.LimitReader(r.Body, 1<<20)).Decode(&req); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", "JSON 解析失败: "+err.Error(), nil)
		return
	}
	sel := map[string]map[string]bool{}
	for _, it := range req.Items {
		if it.Repo == "" {
			continue
		}
		if sel[it.Repo] == nil {
			sel[it.Repo] = map[string]bool{}
		}
		for _, t := range it.Tags {
			if t != "" {
				sel[it.Repo][t] = true
			}
		}
	}
	if len(sel) == 0 {
		errJSON(w, http.StatusBadRequest, "bad_request", "items 为空", nil)
		return
	}

	ctxBg, cancel := context.WithTimeout(context.Background(), 180*time.Second)
	defer cancel()

	resp := deleteResponse{DryRun: req.DryRun, Results: []deleteResult{}}
	removedTrees := map[string]bool{}
	changed := false
	manifestDeleted := false
	deletedTags, untaggedTags := 0, 0

	repos := make([]string, 0, len(sel))
	for k := range sel {
		repos = append(repos, k)
	}
	sort.Strings(repos)

	fail := func(status int, msg string) {
		errJSON(w, status, "registry_error", msg, nil)
	}

	for _, repo := range repos {
		tags, err := a.listTags(ctxBg, repo)
		if err != nil {
			fail(http.StatusBadGateway, "读取 tag 列表失败: "+err.Error())
			return
		}
		tagByDigest := map[string][]string{}
		digestByTag := map[string]string{}
		headFail := map[string]error{}
		for _, t := range tags {
			d, err := a.headManifest(ctxBg, repo, t)
			if err != nil {
				headFail[t] = err
				continue
			}
			digestByTag[t] = d
			tagByDigest[d] = append(tagByDigest[d], t)
		}
		selTags := make([]string, 0, len(sel[repo]))
		for t := range sel[repo] {
			selTags = append(selTags, t)
		}
		sort.Strings(selTags)
		perDigest := map[string][]string{}
		for _, t := range selTags {
			d, ok := digestByTag[t]
			if !ok {
				msg := "tag 不存在"
				if err := headFail[t]; err != nil {
					msg = err.Error()
				}
				resp.Results = append(resp.Results, deleteResult{Repo: repo, Tag: t, Action: "not_found", Message: msg})
				continue
			}
			perDigest[d] = append(perDigest[d], t)
		}
		digests := make([]string, 0, len(perDigest))
		for d := range perDigest {
			digests = append(digests, d)
		}
		sort.Strings(digests)
		for _, d := range digests {
			sels := perDigest[d]
			sort.Strings(sels)
			all := tagByDigest[d]
			remaining := diffTags(all, sels)
			full := len(remaining) == 0
			if req.DryRun {
				act := "untag"
				if full {
					act = "delete_manifest"
				}
				for _, t := range sels {
					var rem []string
					if !full {
						rem = remaining
					}
					resp.Results = append(resp.Results, deleteResult{Repo: repo, Tag: t, Digest: d, Action: act, RemainingTags: rem})
				}
				if full {
					removedTrees[repo+"@"+d] = true
				}
				continue
			}
			if full {
				if err := a.deleteManifest(ctxBg, repo, d); err != nil {
					for _, t := range sels {
						resp.Results = append(resp.Results, deleteResult{Repo: repo, Tag: t, Digest: d, Action: "error", Message: err.Error()})
					}
					continue
				}
				manifestDeleted = true
				changed = true
				deletedTags += len(sels)
				for _, t := range sels {
					resp.Results = append(resp.Results, deleteResult{Repo: repo, Tag: t, Digest: d, Action: "deleted_manifest"})
				}
				continue
			}
			// 只 untag：取 manifest 原文 → 删 digest → 用剩余 tag 重新 PUT 回去
			mf, err := a.getManifest(ctxBg, repo, d)
			if err != nil {
				for _, t := range sels {
					resp.Results = append(resp.Results, deleteResult{Repo: repo, Tag: t, Digest: d, Action: "error", Message: "读取 manifest 失败: " + err.Error()})
				}
				continue
			}
			if err := a.deleteManifest(ctxBg, repo, d); err != nil {
				for _, t := range sels {
					resp.Results = append(resp.Results, deleteResult{Repo: repo, Tag: t, Digest: d, Action: "error", Message: err.Error()})
				}
				continue
			}
			var failTags []string
			for _, rt := range remaining {
				if err := a.putManifest(ctxBg, repo, rt, mf.Body, mf.ContentType); err != nil {
					failTags = append(failTags, rt)
				}
			}
			if len(failTags) > 0 {
				var still []string
				for _, rt := range failTags {
					if err := a.putManifest(ctxBg, repo, rt, mf.Body, mf.ContentType); err != nil {
						still = append(still, rt+": "+err.Error())
					}
				}
				if len(still) > 0 {
					for _, t := range sels {
						resp.Results = append(resp.Results, deleteResult{Repo: repo, Tag: t, Digest: d, Action: "error", Message: "untag 后恢复剩余 tag 失败: " + strings.Join(still, "; ")})
					}
					continue
				}
			}
			changed = true
			untaggedTags += len(sels)
			for _, t := range sels {
				resp.Results = append(resp.Results, deleteResult{Repo: repo, Tag: t, Digest: d, Action: "untagged", RemainingTags: remaining})
			}
		}
	}

	if req.DryRun && len(removedTrees) > 0 {
		a.idx.Invalidate()
		if idx, err := a.idx.Get(); err == nil {
			var est int64
			for blob, refs := range idx.BlobRefs {
				if len(refs) == 0 {
					continue
				}
				allRemoved := true
				for k := range refs {
					if !removedTrees[k] {
						allRemoved = false
						break
					}
				}
				if allRemoved {
					est += idx.BlobSizes[blob]
				}
			}
			resp.EstimateFreedBytes = est
		}
	}
	if changed {
		a.idx.Invalidate()
		a.gc.storageInvalidate()
	}
	if !req.DryRun && req.GC && manifestDeleted {
		resp.GCStarted = a.gc.Start(req.DeleteUntagged)
		if !resp.GCStarted {
			resp.Message = "GC 已在进行中，未重复触发"
		}
	} else if !req.DryRun && req.GC && !manifestDeleted && untaggedTags > 0 {
		resp.Message = "只有 untag（同一 digest 仍有其他 tag 在用），没有删除 manifest，不会释放磁盘空间，未触发 GC"
	}
	if !req.DryRun && changed {
		a.audit(ctx, r, "delete_tags", "ok", fmt.Sprintf("repos=%d deleted_manifest_tags=%d untagged=%d gc=%v", len(repos), deletedTags, untaggedTags, req.GC))
	}
	okJSON(w, http.StatusOK, resp)
}