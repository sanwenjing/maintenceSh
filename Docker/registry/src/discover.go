package main

import (
	"encoding/json"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
)

// ---------- 发现页统计：拉取次数 + 点赞 ----------

const pullDedupWindow = 5 * time.Minute

type StarEntry struct {
	User string `json:"user"`
	At   string `json:"at"`
}

type RepoDiscovery struct {
	Pulls       int64       `json:"pulls"`
	FirstPullAt string      `json:"first_pull_at,omitempty"`
	LastPullAt  string      `json:"last_pull_at,omitempty"`
	Stars       []StarEntry `json:"stars,omitempty"`
}

type discoveryFile struct {
	Repos map[string]*RepoDiscovery `json:"repos"`
}

type Engagement struct {
	Pulls      int64  `json:"pulls"`
	Stars      int    `json:"stars"`
	Starred    bool   `json:"starred"`
	LastPullAt string `json:"last_pull_at,omitempty"`
}

// DiscoveryStore 把点赞和拉取计数存在 AdminDataDir/discovery.json（0600）。
// 拉取按 (repo, ip, 5 分钟) 去重，口径是“拉取会话数”而不是单个 HTTP 请求数。
type DiscoveryStore struct {
	mu   sync.Mutex
	path string
	data discoveryFile
	seen map[string]time.Time
}

func newDiscoveryStore(adminDir string) *DiscoveryStore {
	s := &DiscoveryStore{
		path: filepath.Join(adminDir, "discovery.json"),
		seen: map[string]time.Time{},
	}
	s.data.Repos = map[string]*RepoDiscovery{}
	if b, err := os.ReadFile(s.path); err == nil {
		var f discoveryFile
		if json.Unmarshal(b, &f) == nil {
			if f.Repos == nil {
				f.Repos = map[string]*RepoDiscovery{}
			}
			s.data = f
		}
	}
	return s
}

func (s *DiscoveryStore) saveLocked() {
	b, err := json.MarshalIndent(s.data, "", "  ")
	if err != nil {
		return
	}
	tmp := s.path + ".tmp"
	if err := os.WriteFile(tmp, b, 0o600); err != nil {
		return
	}
	if err := os.Rename(tmp, s.path); err != nil {
		_ = os.Remove(tmp)
	}
}

func (s *DiscoveryStore) ensureLocked(repo string) *RepoDiscovery {
	r := s.data.Repos[repo]
	if r == nil {
		r = &RepoDiscovery{}
		s.data.Repos[repo] = r
	}
	return r
}

func (s *DiscoveryStore) RecordPull(repo, ip string) {
	if s == nil || repo == "" {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	now := time.Now()
	key := repo + "\x00" + ip
	if t, ok := s.seen[key]; ok && now.Sub(t) < pullDedupWindow {
		return
	}
	if len(s.seen) > 4096 {
		for k, t := range s.seen {
			if now.Sub(t) >= pullDedupWindow {
				delete(s.seen, k)
			}
		}
	}
	s.seen[key] = now
	r := s.ensureLocked(repo)
	r.Pulls++
	ts := now.UTC().Format(time.RFC3339)
	if r.FirstPullAt == "" {
		r.FirstPullAt = ts
	}
	r.LastPullAt = ts
	s.saveLocked()
}

func (s *DiscoveryStore) SetStar(repo, user string, on bool) int {
	if s == nil || repo == "" || user == "" {
		return 0
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	r := s.ensureLocked(repo)
	idx := -1
	for i, st := range r.Stars {
		if st.User == user {
			idx = i
			break
		}
	}
	if on && idx < 0 {
		r.Stars = append(r.Stars, StarEntry{User: user, At: time.Now().UTC().Format(time.RFC3339)})
	} else if !on && idx >= 0 {
		r.Stars = append(r.Stars[:idx], r.Stars[idx+1:]...)
	}
	s.saveLocked()
	return len(r.Stars)
}

func (s *DiscoveryStore) Summary(repo, viewer string) (pulls int64, stars int, starred bool, lastPull string) {
	if s == nil || repo == "" {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	r := s.data.Repos[repo]
	if r == nil {
		return
	}
	pulls, stars, lastPull = r.Pulls, len(r.Stars), r.LastPullAt
	if viewer != "" {
		for _, st := range r.Stars {
			if st.User == viewer {
				starred = true
				break
			}
		}
	}
	return
}

// Prune 清掉 registry 里已经不存在的仓库的统计/点赞（删除 tag + GC 后仓库消失时触发）。
func (s *DiscoveryStore) Prune(existing []string) {
	if s == nil {
		return
	}
	keep := make(map[string]bool, len(existing))
	for _, n := range existing {
		keep[n] = true
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	changed := false
	for name := range s.data.Repos {
		if !keep[name] {
			delete(s.data.Repos, name)
			changed = true
		}
	}
	if changed {
		s.saveLocked()
	}
}

// ---------- 统一实体：项目（有文档） + 镜像仓库（裸仓库自动卡片） ----------

func maxTimeString(a, b string) string {
	if a == "" {
		return b
	}
	if b == "" {
		return a
	}
	ta, ea := time.Parse(time.RFC3339Nano, a)
	tb, eb := time.Parse(time.RFC3339Nano, b)
	if ea == nil && eb == nil {
		if tb.After(ta) {
			return b
		}
		return a
	}
	if b > a {
		return b
	}
	return a
}

func pickLatestTag(tags []TagInfo) (TagInfo, bool) {
	if len(tags) == 0 {
		return TagInfo{}, false
	}
	for _, t := range tags {
		if t.Tag == "latest" {
			return t, true
		}
	}
	return tags[len(tags)-1], true
}

func repoInfoFromIndex(idx *Index, name string) (RepoInfo, bool) {
	if idx == nil {
		return RepoInfo{}, false
	}
	for _, r := range idx.Repos {
		if r.Name == name {
			return r, true
		}
	}
	return RepoInfo{}, false
}

func indexHasRepo(idx *Index, name string) bool {
	if idx == nil {
		return false
	}
	if tags, ok := idx.Tags[name]; ok {
		// 没有任何 tag 的仓库目录（删掉最后一个 tag + GC 后目录会残留）对公开侧等同于不存在。
		return len(tags) > 0
	}
	_, ok := repoInfoFromIndex(idx, name)
	return ok
}

func applyRepoFields(pp *PublicProject, idx *Index, disc *DiscoveryStore, viewer string) {
	name := pp.Name
	if pp.Kind == "" {
		pp.Kind = "project"
	}
	pp.HasRepo = false
	if idx != nil {
		if tags, ok := idx.Tags[name]; ok && len(tags) > 0 {
			pp.HasRepo = true
			pp.TagCount = len(tags)
			if ri, ok := repoInfoFromIndex(idx, name); ok {
				pp.Size = ri.Size
			}
			if latest, ok := pickLatestTag(tags); ok {
				pp.LatestTag = latest.Tag
				pp.LatestDigest = latest.Digest
			}
			archSet := map[string]bool{}
			updated := ""
			for _, t := range tags {
				for _, a := range t.Archs {
					archSet[a] = true
				}
				updated = maxTimeString(updated, t.Created)
			}
			pp.RepoUpdatedAt = updated
			archs := make([]string, 0, len(archSet))
			for a := range archSet {
				archs = append(archs, a)
			}
			sort.Strings(archs)
			pp.RepoArchs = archs
		}
	}
	pulls, stars, starred, lastPull := disc.Summary(name, viewer)
	pp.Pulls = pulls
	pp.Stars = stars
	pp.Starred = starred
	pp.LastPullAt = lastPull
}

func (a *App) publicEntities(ctx *AuthCtx, includeUnpublished bool) []*PublicProject {
	isAdmin := includeUnpublished && ctx != nil && ctx.User.Role == "admin"
	viewer := ""
	if ctx != nil && ctx.User != nil {
		viewer = ctx.User.Username
	}
	idx, _ := a.idx.Get()
	out := []*PublicProject{}
	seen := map[string]bool{}
	for _, name := range a.projects.ListNames() {
		pp, _, _ := a.projectPublic(name)
		if !pp.Published && !isAdmin {
			continue
		}
		if ctx != nil {
			pp.CanManage = a.canManageProject(ctx.User, name)
		}
		applyRepoFields(pp, idx, a.disc, viewer)
		out = append(out, pp)
		seen[name] = true
	}
	if idx != nil {
		for _, ri := range idx.Repos {
			if len(idx.Tags[ri.Name]) == 0 {
				// 空仓库（只剩目录、没有任何 tag）不上发现页
				continue
			}
			if seen[ri.Name] {
				continue
			}
			if a.projects.Exists(ri.Name) {
				// 项目目录存在但未发布/校验不过：admin 已在上面看到项目视图；
				// 匿名只展示可拉的裸仓库卡片，不泄露项目文档内容。
				if isAdmin {
					continue
				}
			}
			e := &PublicProject{
				Name: ri.Name, Title: ri.Name, Summary: "", Tags: []string{}, Archs: []string{},
				Kind: "repo", Published: true, Visibility: "public",
			}
			if ctx != nil && ctx.User.Role == "admin" {
				e.CanManage = true
			}
			applyRepoFields(e, idx, a.disc, viewer)
			out = append(out, e)
			seen[ri.Name] = true
		}
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Name < out[j].Name })
	return out
}

func entityMatches(pp *PublicProject, idx *Index, q string) bool {
	if projectMatches(pp, q) {
		return true
	}
	if strings.Contains(strings.ToLower(pp.LatestTag), q) {
		return true
	}
	for _, a := range pp.RepoArchs {
		if strings.Contains(strings.ToLower(a), q) {
			return true
		}
	}
	if idx != nil {
		for _, t := range idx.Tags[pp.Name] {
			if strings.Contains(strings.ToLower(t.Tag), q) {
				return true
			}
		}
	}
	return false
}

func (a *App) handlePublicProjects(w http.ResponseWriter, r *http.Request) {
	q := strings.ToLower(strings.TrimSpace(r.URL.Query().Get("q")))
	viewerCtx, _ := a.authCtx(r)
	idx, _ := a.idx.Get()
	out := []*PublicProject{}
	for _, pp := range a.publicEntities(viewerCtx, false) {
		if q != "" && !entityMatches(pp, idx, q) {
			continue
		}
		out = append(out, pp)
	}
	okJSON(w, http.StatusOK, map[string]any{"projects": out, "total": len(out)})
}

func (a *App) handleAdminProjects(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	out := a.publicEntities(ctx, true)
	okJSON(w, http.StatusOK, map[string]any{"projects": out, "total": len(out)})
}

func (a *App) handlePublicStar(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	name := pathProjectName(r)
	var req struct {
		Starred *bool `json:"starred"`
	}
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096)).Decode(&req); err != nil || req.Starred == nil {
		errJSON(w, http.StatusBadRequest, "invalid_request", "请求体需包含 starred(true 或 false)", nil)
		return
	}
	idx, _ := a.idx.Get()
	repoExists := indexHasRepo(idx, name)
	projExists := validName(name) == nil && a.projects.Exists(name)
	if !projExists && !repoExists {
		errJSON(w, http.StatusNotFound, "not_found", "项目或仓库不存在", nil)
		return
	}
	if projExists && ctx.User.Role != "admin" && !a.canManageProject(ctx.User, name) {
		pp, _, _ := a.projectPublic(name)
		if !pp.Published && !repoExists {
			errJSON(w, http.StatusNotFound, "not_found", "项目或仓库不存在", nil)
			return
		}
	}
	stars := a.disc.SetStar(name, ctx.User.Username, *req.Starred)
	okJSON(w, http.StatusOK, map[string]any{"name": name, "starred": *req.Starred, "stars": stars})
}