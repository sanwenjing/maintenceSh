package main

import (
	"archive/tar"
	"compress/gzip"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"sync"
	"unicode/utf8"
)

// ---------- 路径与大小约束 ----------

const (
	maxFileSize     = int64(2 << 20)
	maxProjectSize  = int64(10 << 20)
	maxProjectFiles = 100
	maxReadmeSize   = 64 * 1024
)

var (
	projectNameRe = regexp.MustCompile(`^[a-z0-9][a-z0-9._-]{1,47}$`)
	scopeNameRe   = regexp.MustCompile(`^[a-z0-9][a-z0-9_-]{0,19}$`)
	relSegRe      = regexp.MustCompile(`^[A-Za-z0-9_@+][A-Za-z0-9._@+-]*$`)
)

func validProjectPart(n string) error {
	if !projectNameRe.MatchString(n) || strings.Contains(n, "..") {
		return errors.New("项目名不合法：小写字母或数字开头，可含 . _ -，长度 2~48")
	}
	return nil
}

// validName 接受历史/管理员的单段项目名（如 web），或普通用户的 <用户名>/<项目名>（如 alice/notes）。
func validName(n string) error {
	if n == "" || len(n) > 82 || strings.Contains(n, "..") {
		return errors.New("项目名不合法：单段名，或 <用户名>/<项目名>（小写字母/数字/._-）")
	}
	parts := strings.Split(n, "/")
	switch len(parts) {
	case 1:
		return validProjectPart(n)
	case 2:
		if !usernameRe.MatchString(parts[0]) {
			return errors.New("项目命名空间不合法：应为 <用户名>/<项目名>，用户名为小写字母开头、可含数字/_/-")
		}
		if err := validProjectPart(parts[1]); err != nil {
			return err
		}
		return nil
	default:
		return errors.New("项目名不合法：最多一层 <用户名>/<项目名>")
	}
}

func validScope(s string) error {
	if !scopeNameRe.MatchString(s) {
		return errors.New("scope（目录）不合法：小写字母/数字/-/_（如 common、amd64、arm64）")
	}
	return nil
}

func validRel(p string) error {
	if p == "" || len(p) > 200 {
		return errors.New("文件路径不合法")
	}
	if strings.HasPrefix(p, "/") {
		return errors.New("文件路径不能以 / 开头")
	}
	segs := strings.Split(p, "/")
	if len(segs) > 5 {
		return errors.New("路径层级过深（最多 5 层）")
	}
	for _, sg := range segs {
		if sg == "." || sg == ".." || sg == "" {
			return errors.New("文件路径不能包含 . 或 .. 或空段")
		}
		if !relSegRe.MatchString(sg) {
			return errors.New("文件路径含非法字符: " + sg)
		}
		if strings.EqualFold(sg, ".env") {
			return errors.New("不能上传 .env（真实凭据），请用 env.example 作模板")
		}
	}
	return nil
}

// ---------- 项目存储 ----------

type FileMeta struct {
	Size       int64  `json:"size"`
	SHA256     string `json:"sha256"`
	Uploader   string `json:"uploader"`
	UploadedAt string `json:"uploaded_at"`
}

type ProjectMeta struct {
	Name      string              `json:"name"`
	Owner     string              `json:"owner,omitempty"`
	CreatedAt string              `json:"created_at"`
	UpdatedAt string              `json:"updated_at"`
	Files     map[string]FileMeta `json:"files"`
}

type FileItem struct {
	Scope      string `json:"scope"`
	Path       string `json:"path"`
	Size       int64  `json:"size"`
	SHA256     string `json:"sha256"`
	Uploader   string `json:"uploader,omitempty"`
	UploadedAt string `json:"uploaded_at,omitempty"`
}

type ProjectStore struct {
	root string
	mu   sync.Mutex
}

func newProjectStore(adminDataDir string) *ProjectStore {
	return &ProjectStore{root: filepath.Join(adminDataDir, "projects")}
}

func (s *ProjectStore) metaPath(name string) string {
	return filepath.Join(s.root, filepath.FromSlash(name), "project.json")
}

func (s *ProjectStore) dirPath(name string) string {
	return filepath.Join(s.root, filepath.FromSlash(name))
}

func (s *ProjectStore) loadMetaLocked(name string) *ProjectMeta {
	m := &ProjectMeta{Name: name, Files: map[string]FileMeta{}}
	var disk ProjectMeta
	if err := readJSONFile(s.metaPath(name), &disk); err == nil {
		m.Owner = disk.Owner
		m.CreatedAt = disk.CreatedAt
		m.UpdatedAt = disk.UpdatedAt
		if disk.Files != nil {
			m.Files = disk.Files
		}
	}
	return m
}

func (s *ProjectStore) saveMetaLocked(m *ProjectMeta) error {
	b, _ := json.MarshalIndent(m, "", "  ")
	return writeFileAtomic(s.metaPath(m.Name), b, 0o644)
}

func (s *ProjectStore) Exists(name string) bool {
	if validName(name) != nil {
		return false
	}
	fi, err := os.Stat(s.metaPath(name))
	return err == nil && !fi.IsDir()
}

func (s *ProjectStore) ListNames() []string {
	ents, err := os.ReadDir(s.root)
	if err != nil {
		return []string{}
	}
	out := []string{}
	addIfProject := func(name string) {
		if validName(name) != nil {
			return
		}
		if fi, err := os.Stat(s.metaPath(name)); err == nil && !fi.IsDir() {
			out = append(out, name)
		}
	}
	for _, e := range ents {
		if !e.IsDir() {
			continue
		}
		top := e.Name()
		// 历史/管理员单段项目
		addIfProject(top)
		// 普通用户命名空间 <用户名>/<项目名>（只向下扫一层）
		children, cerr := os.ReadDir(filepath.Join(s.root, top))
		if cerr != nil {
			continue
		}
		for _, ch := range children {
			if ch.IsDir() {
				addIfProject(top + "/" + ch.Name())
			}
		}
	}
	sort.Strings(out)
	return out
}

// Ensure 创建一个空项目目录（含 project.json，记录 owner）。已存在则返回冲突错误。
func (s *ProjectStore) Ensure(name, owner string) error {
	if err := validName(name); err != nil {
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, err := os.Stat(s.metaPath(name)); err == nil {
		return errors.New("项目已存在")
	}
	now := nowStr()
	m := &ProjectMeta{Name: name, Owner: owner, CreatedAt: now, UpdatedAt: now, Files: map[string]FileMeta{}}
	if err := os.MkdirAll(s.dirPath(name), 0o700); err != nil {
		return err
	}
	return s.saveMetaLocked(m)
}

// DeleteProject 删除整个项目目录；命名空间目录删空后顺带移除。
func (s *ProjectStore) DeleteProject(name string) error {
	if err := validName(name); err != nil {
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	dir := s.dirPath(name)
	if _, err := os.Stat(dir); errors.Is(err, os.ErrNotExist) {
		return errNotFound
	}
	if err := os.RemoveAll(dir); err != nil {
		return err
	}
	if parts := strings.Split(name, "/"); len(parts) == 2 {
		_ = os.Remove(filepath.Join(s.root, parts[0])) // 仅在命名空间目录已空时成功
	}
	return nil
}

func (s *ProjectStore) Meta(name string) *ProjectMeta {
	s.mu.Lock()
	defer s.mu.Unlock()
	m := s.loadMetaLocked(name)
	c := &ProjectMeta{Name: m.Name, Owner: m.Owner, CreatedAt: m.CreatedAt, UpdatedAt: m.UpdatedAt, Files: make(map[string]FileMeta, len(m.Files))}
	for k, v := range m.Files {
		c.Files[k] = v
	}
	return c
}

func (s *ProjectStore) ListFiles(name string) []FileItem {
	m := s.Meta(name)
	out := make([]FileItem, 0, len(m.Files))
	for key, fm := range m.Files {
		parts := strings.SplitN(key, "/", 2)
		if len(parts) != 2 {
			continue
		}
		out = append(out, FileItem{Scope: parts[0], Path: parts[1], Size: fm.Size, SHA256: fm.SHA256, Uploader: fm.Uploader, UploadedAt: fm.UploadedAt})
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Scope != out[j].Scope {
			return out[i].Scope < out[j].Scope
		}
		return out[i].Path < out[j].Path
	})
	return out
}

func (s *ProjectStore) Archs(name string) []string {
	m := s.Meta(name)
	set := map[string]bool{}
	for key := range m.Files {
		sc := strings.SplitN(key, "/", 2)[0]
		if sc != "common" {
			set[sc] = true
		}
	}
	out := make([]string, 0, len(set))
	for k := range set {
		out = append(out, k)
	}
	sort.Strings(out)
	return out
}

func (s *ProjectStore) WriteFile(name, scope, rel string, data []byte, uploader string) (FileMeta, error) {
	if err := validName(name); err != nil {
		return FileMeta{}, err
	}
	if err := validScope(scope); err != nil {
		return FileMeta{}, err
	}
	if err := validRel(rel); err != nil {
		return FileMeta{}, err
	}
	if int64(len(data)) > maxFileSize {
		return FileMeta{}, errors.New("单文件超过 2MB 上限")
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	m := s.loadMetaLocked(name)
	key := scope + "/" + rel
	var total int64
	for k, fm := range m.Files {
		if k != key {
			total += fm.Size
		}
	}
	if total+int64(len(data)) > maxProjectSize {
		return FileMeta{}, errors.New("项目文件总大小超过 10MB 上限")
	}
	if _, exists := m.Files[key]; !exists && len(m.Files) >= maxProjectFiles {
		return FileMeta{}, fmt.Errorf("项目文件数超过 %d 上限", maxProjectFiles)
	}
	full := filepath.Join(s.root, name, scope, filepath.FromSlash(rel))
	if err := writeFileAtomic(full, data, 0o644); err != nil {
		return FileMeta{}, err
	}
	now := nowStr()
	fm := FileMeta{Size: int64(len(data)), SHA256: sha256hex(string(data)), Uploader: uploader, UploadedAt: now}
	m.Files[key] = fm
	if m.Owner == "" {
		m.Owner = uploader
	}
	if m.CreatedAt == "" {
		m.CreatedAt = now
	}
	m.UpdatedAt = now
	if err := s.saveMetaLocked(m); err != nil {
		return FileMeta{}, err
	}
	return fm, nil
}

func (s *ProjectStore) ReadFile(name, scope, rel string) ([]byte, error) {
	if err := validName(name); err != nil {
		return nil, err
	}
	if err := validScope(scope); err != nil {
		return nil, err
	}
	if err := validRel(rel); err != nil {
		return nil, err
	}
	return os.ReadFile(filepath.Join(s.root, name, scope, filepath.FromSlash(rel)))
}

func (s *ProjectStore) DeleteFile(name, scope, rel string) error {
	if err := validName(name); err != nil {
		return err
	}
	if err := validScope(scope); err != nil {
		return err
	}
	if err := validRel(rel); err != nil {
		return err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	m := s.loadMetaLocked(name)
	key := scope + "/" + rel
	if _, ok := m.Files[key]; !ok {
		return errNotFound
	}
	full := filepath.Join(s.root, name, scope, filepath.FromSlash(rel))
	if err := os.Remove(full); err != nil && !os.IsNotExist(err) {
		return err
	}
	delete(m.Files, key)
	m.UpdatedAt = nowStr()
	return s.saveMetaLocked(m)
}

// ---------- README 规范校验 ----------

type ReadmeIssue struct {
	Line    int    `json:"line,omitempty"`
	Field   string `json:"field,omitempty"`
	Message string `json:"message"`
}

type ReadmeMeta struct {
	Format     string   `json:"format,omitempty"`
	Title      string   `json:"title,omitempty"`
	Summary    string   `json:"summary,omitempty"`
	Tags       []string `json:"tags,omitempty"`
	Archs      []string `json:"archs,omitempty"`
	Version    string   `json:"version,omitempty"`
	Status     string   `json:"status,omitempty"`
	License    string   `json:"license,omitempty"`
	Visibility string   `json:"visibility,omitempty"`
	Maintainer string   `json:"maintainer,omitempty"`
	Source     string   `json:"source,omitempty"`
}

type ReadmeResult struct {
	OK       bool          `json:"ok"`
	Meta     ReadmeMeta    `json:"meta"`
	Errors   []ReadmeIssue `json:"errors"`
	Warnings []ReadmeIssue `json:"warnings"`
}

var allowedLicenses = map[string]bool{
	"MIT": true, "Apache-2.0": true, "BSD-2-Clause": true, "BSD-3-Clause": true,
	"GPL-2.0": true, "GPL-3.0": true, "LGPL-2.1": true, "LGPL-3.0": true,
	"AGPL-3.0": true, "MPL-2.0": true, "Unlicense": true, "CC0-1.0": true,
	"internal": true,
}

func unquoteYAML(v string) string {
	v = strings.TrimSpace(v)
	if len(v) >= 2 {
		if (v[0] == '"' && v[len(v)-1] == '"') || (v[0] == '\'' && v[len(v)-1] == '\'') {
			return v[1 : len(v)-1]
		}
	}
	return v
}

func parseYAMLList(v string) []string {
	v = strings.TrimSpace(v)
	out := []string{}
	if strings.HasPrefix(v, "[") && strings.HasSuffix(v, "]") {
		inner := v[1 : len(v)-1]
		if strings.TrimSpace(inner) == "" {
			return out
		}
		for _, p := range strings.Split(inner, ",") {
			p = unquoteYAML(strings.TrimSpace(p))
			if p != "" {
				out = append(out, p)
			}
		}
	} else if v != "" {
		out = append(out, unquoteYAML(v))
	}
	return out
}

func parseAndValidateReadme(content []byte, archsAvailable []string) ReadmeResult {
	res := ReadmeResult{Errors: []ReadmeIssue{}, Warnings: []ReadmeIssue{}}
	addErr := func(line int, field, msg string) {
		res.Errors = append(res.Errors, ReadmeIssue{Line: line, Field: field, Message: msg})
	}
	if !utf8.Valid(content) {
		addErr(0, "file", "不是合法的 UTF-8 文本")
		return res
	}
	if len(content) > maxReadmeSize {
		addErr(0, "file", "readme.md 超过 64KB 上限")
		return res
	}
	text := strings.ReplaceAll(string(content), "\r\n", "\n")
	lines := strings.Split(text, "\n")
	if len(lines) == 0 || strings.TrimSpace(lines[0]) != "---" {
		addErr(1, "front_matter", "第一行必须是 --- ，用 front matter 声明元数据（见模板）")
		return res
	}
	end := -1
	for i := 1; i < len(lines); i++ {
		if strings.TrimSpace(lines[i]) == "---" {
			end = i
			break
		}
	}
	if end < 0 {
		addErr(1, "front_matter", "front matter 缺少闭合的 ---")
		return res
	}
	fm := map[string]string{}
	fl := map[string]int{}
	for i := 1; i < end; i++ {
		l := strings.TrimSpace(lines[i])
		if l == "" || strings.HasPrefix(l, "#") {
			continue
		}
		j := strings.Index(l, ":")
		if j <= 0 {
			addErr(i+1, "front_matter", "front matter 这一行应为 key: value")
			continue
		}
		k := strings.ToLower(strings.TrimSpace(l[:j]))
		fm[k] = strings.TrimSpace(l[j+1:])
		fl[k] = i + 1
	}
	get := func(k string) string { return unquoteYAML(fm[k]) }

	meta := ReadmeMeta{Format: get("format")}
	if meta.Format == "" {
		addErr(fl["format"], "format", "缺少必填字段 format（当前版本固定为 1）")
	} else if meta.Format != "1" {
		addErr(fl["format"], "format", "format 目前只支持 1")
	}
	meta.Title = get("title")
	if meta.Title == "" {
		addErr(fl["title"], "title", "缺少必填字段 title")
	} else if n := utf8.RuneCountInString(meta.Title); n > 40 {
		addErr(fl["title"], "title", fmt.Sprintf("title 最长 40 字（现在 %d 字）", n))
	}
	meta.Summary = get("summary")
	if meta.Summary == "" {
		addErr(fl["summary"], "summary", "缺少必填字段 summary")
	} else if n := utf8.RuneCountInString(meta.Summary); n > 80 {
		addErr(fl["summary"], "summary", fmt.Sprintf("summary 最长 80 字（现在 %d 字）", n))
	}

	meta.Archs = parseYAMLList(fm["archs"])
	if len(meta.Archs) == 0 {
		addErr(fl["archs"], "archs", "缺少必填字段 archs（如 archs: [amd64, arm64]），要和已上传的架构目录一一对应")
	} else {
		avail := map[string]bool{}
		for _, a := range archsAvailable {
			avail[a] = true
		}
		declared := map[string]bool{}
		for _, a := range meta.Archs {
			declared[a] = true
			if !scopeNameRe.MatchString(a) {
				addErr(fl["archs"], "archs", fmt.Sprintf("archs 里的 %q 不是合法的架构目录名", a))
			} else if !avail[a] {
				addErr(fl["archs"], "archs", fmt.Sprintf("archs 里声明的 %q 还没有上传任何架构文件（先上传 %s/ 目录下的文件）", a, a))
			}
		}
		for _, a := range archsAvailable {
			if !declared[a] {
				res.Warnings = append(res.Warnings, ReadmeIssue{Field: "archs", Message: fmt.Sprintf("已上传的架构 %q 没有写进 archs", a)})
			}
		}
	}

	meta.License = get("license")
	if meta.License == "" {
		addErr(fl["license"], "license", "缺少必填字段 license（SPDX 标识，如 MIT / Apache-2.0 / BSD-3-Clause；内部项目写 internal）")
	} else if !allowedLicenses[meta.License] {
		addErr(fl["license"], "license", fmt.Sprintf("不认识的 license %q：填 SPDX 标识（MIT、Apache-2.0、BSD-3-Clause、GPL-3.0…）或 internal", meta.License))
	}

	rawTags := parseYAMLList(fm["tags"])
	if len(rawTags) > 5 {
		addErr(fl["tags"], "tags", "tags 最多 5 个")
	}
	tags := make([]string, 0, len(rawTags))
	for _, t := range rawTags {
		if utf8.RuneCountInString(t) > 16 {
			addErr(fl["tags"], "tags", "tag 最长 16 字："+t)
			continue
		}
		tags = append(tags, t)
	}
	meta.Tags = tags

	meta.Status = get("status")
	if meta.Status == "" {
		meta.Status = "stable"
	} else if meta.Status != "stable" && meta.Status != "beta" && meta.Status != "deprecated" {
		addErr(fl["status"], "status", "status 只能是 stable / beta / deprecated")
	}
	meta.Visibility = get("visibility")
	if meta.Visibility == "" {
		meta.Visibility = "public"
	} else if meta.Visibility != "public" && meta.Visibility != "internal" {
		addErr(fl["visibility"], "visibility", "visibility 只能是 public / internal")
	}
	meta.Version = get("version")
	meta.Maintainer = get("maintainer")
	if utf8.RuneCountInString(meta.Maintainer) > 40 {
		addErr(fl["maintainer"], "maintainer", "maintainer 最长 40 字")
	}
	meta.Source = get("source")
	if utf8.RuneCountInString(meta.Source) > 120 {
		addErr(fl["source"], "source", "source 最长 120 字")
	}

	type secInfo struct {
		line    int
		content bool
	}
	sections := map[string]*secInfo{}
	cur := ""
	for i := end + 1; i < len(lines); i++ {
		l := lines[i]
		if strings.HasPrefix(l, "## ") {
			title := strings.TrimSpace(l[3:])
			si, ok := sections[title]
			if !ok {
				si = &secInfo{line: i + 1}
				sections[title] = si
			}
			cur = title
			continue
		}
		if cur != "" && strings.TrimSpace(l) != "" {
			sections[cur].content = true
		}
	}
	for _, sec := range []string{"项目介绍", "端口", "数据与挂载", "环境变量", "部署说明"} {
		si, ok := sections[sec]
		if !ok {
			addErr(0, "section", "缺少必需章节：## "+sec)
		} else if !si.content {
			addErr(si.line, "section", "章节 ## "+sec+" 下没有内容")
		}
	}
	res.Meta = meta
	res.OK = len(res.Errors) == 0
	return res
}

func (a *App) validateReadmeWithArchs(name string, content []byte, archs []string) ReadmeResult {
	res := parseAndValidateReadme(content, archs)
	if res.Meta.Version != "" {
		if !a.tagExists(name, res.Meta.Version) {
			res.Warnings = append(res.Warnings, ReadmeIssue{Field: "version", Message: fmt.Sprintf("version 写的 %q 在 registry 的 %s 仓库里还没有同名 tag", res.Meta.Version, name)})
		}
	}
	return res
}

func (a *App) validateReadme(name string, content []byte) ReadmeResult {
	return a.validateReadmeWithArchs(name, content, a.projects.Archs(name))
}

// ---------- 项目对外视图 ----------

type PublicProject struct {
	Name           string        `json:"name"`
	Owner          string        `json:"owner,omitempty"`
	CanManage      bool          `json:"can_manage,omitempty"`
	Title          string        `json:"title"`
	Summary        string        `json:"summary"`
	Tags           []string      `json:"tags"`
	Archs          []string      `json:"archs"`
	Version        string        `json:"version,omitempty"`
	Status         string        `json:"status,omitempty"`
	License        string        `json:"license,omitempty"`
	Maintainer     string        `json:"maintainer,omitempty"`
	Source         string        `json:"source,omitempty"`
	UpdatedAt      string        `json:"updated_at,omitempty"`
	ReadmeOK       bool          `json:"readme_ok"`
	ReadmeErrors   []ReadmeIssue `json:"readme_errors,omitempty"`
	ReadmeWarnings []ReadmeIssue `json:"readme_warnings,omitempty"`
	Visibility     string        `json:"visibility,omitempty"`
	Published      bool          `json:"published"`
	Deployable     bool          `json:"deployable"`
	DeployArchs    []string      `json:"deployable_archs,omitempty"`

	// 统一发现页字段：kind=project（有文档项目）或 repo（仅镜像仓库）
	Kind           string `json:"kind"`
	HasRepo        bool   `json:"has_repo"`
	TagCount       int    `json:"tag_count"`
	Size           int64  `json:"size"`
	LatestTag      string `json:"latest_tag,omitempty"`
	LatestDigest   string `json:"latest_digest,omitempty"`
	RepoUpdatedAt  string `json:"repo_updated_at,omitempty"`
	RepoArchs      []string `json:"repo_archs,omitempty"`
	Pulls          int64  `json:"pulls"`
	Stars          int    `json:"stars"`
	Starred        bool   `json:"starred,omitempty"`
	LastPullAt     string `json:"last_pull_at,omitempty"`
}

func (a *App) projectPublic(name string) (*PublicProject, string, []FileItem) {
	meta := a.projects.Meta(name)
	owner := meta.Owner
	if owner == "" {
		owner = "admin"
	}
	files := a.projects.ListFiles(name)
	pp := &PublicProject{
		Name: name, Owner: owner, Title: name, Tags: []string{}, Archs: a.projects.Archs(name),
		UpdatedAt: meta.UpdatedAt, Status: "stable", Kind: "project",
	}
	if pp.Archs == nil {
		pp.Archs = []string{}
	}
	pp.DeployArchs = []string{}
	for _, f := range files {
		if f.Scope != "common" && f.Path == "docker-compose.yml" {
			pp.DeployArchs = append(pp.DeployArchs, f.Scope)
		}
	}
	pp.Deployable = len(pp.DeployArchs) > 0
	readme, err := a.projects.ReadFile(name, "common", "readme.md")
	if err != nil {
		pp.ReadmeErrors = []ReadmeIssue{{Field: "file", Message: "还没有上传 common/readme.md"}}
		return pp, "", files
	}
	res := a.validateReadme(name, readme)
	pp.ReadmeOK = res.OK
	pp.ReadmeErrors = res.Errors
	pp.ReadmeWarnings = res.Warnings
	if len(pp.ReadmeErrors) == 0 {
		pp.ReadmeErrors = nil
	}
	if res.Meta.Title != "" {
		pp.Title = res.Meta.Title
	}
	pp.Summary = res.Meta.Summary
	pp.Tags = res.Meta.Tags
	if pp.Tags == nil {
		pp.Tags = []string{}
	}
	pp.Version = res.Meta.Version
	if res.Meta.Status != "" {
		pp.Status = res.Meta.Status
	}
	pp.License = res.Meta.License
	pp.Maintainer = res.Meta.Maintainer
	pp.Source = res.Meta.Source
	pp.Visibility = res.Meta.Visibility
	if pp.Visibility == "" {
		pp.Visibility = "public"
	}
	pp.Published = res.OK && pp.Visibility != "internal"
	return pp, stripReadmeFrontMatter(readme), files
}

// stripReadmeFrontMatter 去掉 readme.md 开头的 YAML front matter，返回供页面展示的正文。
func stripReadmeFrontMatter(content []byte) string {
	text := strings.ReplaceAll(string(content), "\r\n", "\n")
	lines := strings.Split(text, "\n")
	if len(lines) == 0 || strings.TrimSpace(lines[0]) != "---" {
		return text
	}
	for i := 1; i < len(lines); i++ {
		if strings.TrimSpace(lines[i]) == "---" {
			return strings.TrimLeft(strings.Join(lines[i+1:], "\n"), "\n")
		}
	}
	return text
}

func filesView(items []FileItem, withUploader bool) []map[string]any {
	out := make([]map[string]any, 0, len(items))
	for _, f := range items {
		m := map[string]any{"scope": f.Scope, "path": f.Path, "size": f.Size, "sha256": f.SHA256}
		if withUploader {
			m["uploader"] = f.Uploader
			m["uploaded_at"] = f.UploadedAt
		}
		out = append(out, m)
	}
	return out
}

func projectMatches(pp *PublicProject, q string) bool {
	if strings.Contains(strings.ToLower(pp.Name), q) || strings.Contains(strings.ToLower(pp.Title), q) || strings.Contains(strings.ToLower(pp.Summary), q) {
		return true
	}
	for _, t := range pp.Tags {
		if strings.Contains(strings.ToLower(t), q) {
			return true
		}
	}
	return false
}

func (a *App) handlePublicProject(w http.ResponseWriter, r *http.Request) {
	name := pathProjectName(r)
	viewerCtx, _ := a.authCtx(r)
	isAdmin := viewerCtx != nil && viewerCtx.User.Role == "admin"
	isOwner := viewerCtx != nil && a.canWriteProject(viewerCtx.User, name)
	viewer := ""
	var viewerUser *User
	if viewerCtx != nil && viewerCtx.User != nil {
		viewer = viewerCtx.User.Username
		viewerUser = viewerCtx.User
	}
	idx, _ := a.idx.Get()
	repoExists := indexHasRepo(idx, name)
	projExists := validName(name) == nil && a.projects.Exists(name)
	if !projExists && !repoExists {
		errJSON(w, http.StatusNotFound, "not_found", "项目或镜像仓库不存在", nil)
		return
	}
	var pp *PublicProject
	var readme string
	files := []FileItem{}
	if projExists {
		p, rd, fs := a.projectPublic(name)
		if p.Published || isAdmin || isOwner {
			pp, readme, files = p, rd, fs
		}
	}
	if pp == nil {
		// 匿名用户看不到未发布/校验不过的项目文档，但同名镜像仓库本身是匿名可拉的，按裸仓库展示。
		if !repoExists {
			errJSON(w, http.StatusNotFound, "not_found", "项目不存在或未发布", nil)
			return
		}
		pp = &PublicProject{
			Name: name, Title: name, Summary: "", Tags: []string{}, Archs: []string{},
			Kind: "repo", Published: true, Visibility: "public",
		}
	}
	pp.CanManage = a.canWriteProject(viewerUser, name)
	applyRepoFields(pp, idx, a.disc, viewer)

	archDetails := []map[string]any{}
	envSchemas := map[string][]EnvField{}
	for _, arch := range pp.Archs {
		hasCompose, hasEnv := false, false
		archFiles := []FileItem{}
		for _, f := range files {
			if f.Scope == arch {
				archFiles = append(archFiles, f)
				if f.Path == "docker-compose.yml" {
					hasCompose = true
				}
				if f.Path == "env.example" {
					hasEnv = true
				}
			}
		}
		schema := []EnvField{}
		if b, err := a.projects.ReadFile(name, arch, "env.example"); err == nil {
			schema = parseEnvExample(b)
		}
		envSchemas[arch] = schema
		archDetails = append(archDetails, map[string]any{
			"name": arch, "has_compose": hasCompose, "has_env": hasEnv, "deployable": hasCompose,
			"files": filesView(archFiles, isAdmin || isOwner),
		})
	}
	images := []TagInfo{}
	if idx != nil {
		if t, ok := idx.Tags[name]; ok && t != nil {
			images = t
		}
	}
	commonFiles := []FileItem{}
	for _, f := range files {
		if f.Scope == "common" {
			commonFiles = append(commonFiles, f)
		}
	}
	lastPull := ""
	if pulls, stars, starred, lp := a.disc.Summary(name, viewer); true {
		pp.Pulls, pp.Stars, pp.Starred, pp.LastPullAt = pulls, stars, starred, lp
		lastPull = lp
	}
	engagement := Engagement{Pulls: pp.Pulls, Stars: pp.Stars, Starred: pp.Starred, LastPullAt: lastPull}
	okJSON(w, http.StatusOK, map[string]any{
		"project":          pp,
		"kind":             pp.Kind,
		"readme":           readme,
		"files":            filesView(files, isAdmin || isOwner),
		"common_files":     filesView(commonFiles, isAdmin || isOwner),
		"archs":            archDetails,
		"env_schemas":      envSchemas,
		"images":           images,
		"deployable_archs": pp.DeployArchs,
		"registry_addr":    a.cfg.RegistryPublicAddr,
		"engagement":       engagement,
	})
}

func serveFileBytes(w http.ResponseWriter, rel string, data []byte) {
	ct := "text/plain; charset=utf-8"
	lower := strings.ToLower(rel)
	switch {
	case strings.HasSuffix(lower, ".md"):
		ct = "text/markdown; charset=utf-8"
	case strings.HasSuffix(lower, ".yml"), strings.HasSuffix(lower, ".yaml"):
		ct = "text/yaml; charset=utf-8"
	case strings.HasSuffix(lower, ".json"):
		ct = "application/json; charset=utf-8"
	case strings.HasSuffix(lower, ".sh"):
		ct = "text/x-shellscript; charset=utf-8"
	}
	w.Header().Set("Content-Type", ct)
	w.Header().Set("X-Content-Type-Options", "nosniff")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(data)
}

func (a *App) handlePublicFile(w http.ResponseWriter, r *http.Request) {
	name := pathProjectName(r)
	scope := r.PathValue("scope")
	rel := r.PathValue("path")
	if validName(name) != nil || validScope(scope) != nil || validRel(rel) != nil {
		errJSON(w, http.StatusNotFound, "not_found", "文件不存在", nil)
		return
	}
	viewerCtx, _ := a.authCtx(r)
	isAdmin := viewerCtx != nil && viewerCtx.User.Role == "admin"
	isOwner := viewerCtx != nil && a.canManageProject(viewerCtx.User, name)
	if !isAdmin && !isOwner {
		pp, _, _ := a.projectPublic(name)
		if !pp.Published {
			errJSON(w, http.StatusNotFound, "not_found", "文件不存在", nil)
			return
		}
	}
	data, err := a.projects.ReadFile(name, scope, rel)
	if err != nil {
		errJSON(w, http.StatusNotFound, "not_found", "文件不存在", nil)
		return
	}
	serveFileBytes(w, rel, data)
}

func (a *App) handleAdminFileList(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	name := pathProjectName(r)
	if validName(name) != nil || !a.projects.Exists(name) {
		errJSON(w, http.StatusNotFound, "not_found", "项目不存在", nil)
		return
	}
	if !a.canManageProject(ctx.User, name) {
		errJSON(w, http.StatusForbidden, "forbidden", "只能管理自己的项目", nil)
		return
	}
	okJSON(w, http.StatusOK, map[string]any{"project": name, "owner": a.projectOwner(name), "files": filesView(a.projects.ListFiles(name), true)})
}

func (a *App) handleFilePut(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	name := pathProjectName(r)
	scope := r.PathValue("scope")
	rel := r.PathValue("path")
	if err := validName(name); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
		return
	}
	if !a.canWriteProject(ctx.User, name) {
		errJSON(w, http.StatusForbidden, "forbidden", "只能管理自己的项目（普通用户项目须位于 <用户名>/ 命名空间下）", nil)
		return
	}
	if err := validScope(scope); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
		return
	}
	if err := validRel(rel); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
		return
	}
	data, err := io.ReadAll(io.LimitReader(r.Body, maxFileSize+1))
	if err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", "读取请求体失败", nil)
		return
	}
	if int64(len(data)) > maxFileSize {
		errJSON(w, http.StatusBadRequest, "bad_request", "单文件超过 2MB 上限", nil)
		return
	}
	if scope == "common" && rel == "readme.md" {
		res := a.validateReadme(name, data)
		if !res.OK {
			errJSON(w, http.StatusBadRequest, "readme_invalid", "README 格式校验未通过，未保存", res.Errors)
			return
		}
		fm, err := a.projects.WriteFile(name, scope, rel, data, ctx.User.Username)
		if err != nil {
			errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
			return
		}
		a.audit(ctx, r, "file_upload", "ok", fmt.Sprintf("%s %s/%s %dB", name, scope, rel, len(data)))
		okJSON(w, http.StatusOK, map[string]any{"file": fm, "readme": res})
		return
	}
	fm, err := a.projects.WriteFile(name, scope, rel, data, ctx.User.Username)
	if err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
		return
	}
	a.audit(ctx, r, "file_upload", "ok", fmt.Sprintf("%s %s/%s %dB", name, scope, rel, len(data)))
	okJSON(w, http.StatusOK, map[string]any{"file": fm})
}

func (a *App) handleFileGet(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	name := pathProjectName(r)
	scope := r.PathValue("scope")
	rel := r.PathValue("path")
	if validName(name) != nil || validScope(scope) != nil || validRel(rel) != nil {
		errJSON(w, http.StatusNotFound, "not_found", "文件不存在", nil)
		return
	}
	if !a.canManageProject(ctx.User, name) {
		errJSON(w, http.StatusForbidden, "forbidden", "只能管理自己的项目", nil)
		return
	}
	data, err := a.projects.ReadFile(name, scope, rel)
	if err != nil {
		errJSON(w, http.StatusNotFound, "not_found", "文件不存在", nil)
		return
	}
	serveFileBytes(w, rel, data)
}

func (a *App) handleFileDelete(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	name := pathProjectName(r)
	scope := r.PathValue("scope")
	rel := r.PathValue("path")
	if validName(name) != nil || validScope(scope) != nil || validRel(rel) != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", "参数不合法", nil)
		return
	}
	if !a.canManageProject(ctx.User, name) {
		errJSON(w, http.StatusForbidden, "forbidden", "只能管理自己的项目", nil)
		return
	}
	if err := a.projects.DeleteFile(name, scope, rel); err != nil {
		if errors.Is(err, errNotFound) {
			errJSON(w, http.StatusNotFound, "not_found", "文件不存在", nil)
			return
		}
		errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
		return
	}
	a.audit(ctx, r, "file_delete", "ok", fmt.Sprintf("%s %s/%s", name, scope, rel))
	okJSON(w, http.StatusOK, map[string]any{"deleted": true})
}

func (a *App) handleImport(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	name := pathProjectName(r)
	if err := validName(name); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
		return
	}
	if !a.canWriteProject(ctx.User, name) {
		errJSON(w, http.StatusForbidden, "forbidden", "只能管理自己的项目（普通用户项目须位于 <用户名>/ 命名空间下）", nil)
		return
	}
	gz, err := gzip.NewReader(io.LimitReader(r.Body, maxProjectSize*2))
	if err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", "请求体需要是 tar.gz（gzip 压缩）: "+err.Error(), nil)
		return
	}
	defer gz.Close()
	tr := tar.NewReader(gz)
	type impFile struct {
		scope, rel string
		data       []byte
	}
	var list []impFile
	var total int64
	newArchs := map[string]bool{}
	for {
		hdr, err := tr.Next()
		if err == io.EOF {
			break
		}
		if err != nil {
			errJSON(w, http.StatusBadRequest, "bad_request", "tar 解析失败: "+err.Error(), nil)
			return
		}
		if hdr.Typeflag == tar.TypeDir {
			continue
		}
		if hdr.Typeflag != tar.TypeReg && hdr.Typeflag != tar.TypeRegA {
			errJSON(w, http.StatusBadRequest, "bad_request", "只接受普通文件（发现符号链接或特殊文件）: "+hdr.Name, nil)
			return
		}
		n := strings.TrimPrefix(hdr.Name, "./")
		n = strings.TrimPrefix(n, "/")
		parts := strings.Split(n, "/")
		// 兼容「tar czf x.tar.gz <项目名>/」这种带着项目目录一起打包的写法：剥掉第一层项目名
		baseName := name[strings.LastIndex(name, "/")+1:]
		if len(parts) >= 3 && (parts[0] == name || parts[0] == baseName) {
			parts = parts[1:]
			n = strings.Join(parts, "/")
		}
		if len(parts) < 2 {
			errJSON(w, http.StatusBadRequest, "bad_request", "路径需为 <common|架构>/<文件>: "+hdr.Name, nil)
			return
		}
		scope := parts[0]
		rel := strings.Join(parts[1:], "/")
		if err := validScope(scope); err != nil {
			errJSON(w, http.StatusBadRequest, "bad_request", hdr.Name+": "+err.Error(), nil)
			return
		}
		if err := validRel(rel); err != nil {
			errJSON(w, http.StatusBadRequest, "bad_request", hdr.Name+": "+err.Error(), nil)
			return
		}
		data, err := io.ReadAll(io.LimitReader(tr, maxFileSize+1))
		if err != nil {
			errJSON(w, http.StatusBadRequest, "bad_request", "读取条目失败: "+err.Error(), nil)
			return
		}
		if int64(len(data)) > maxFileSize {
			errJSON(w, http.StatusBadRequest, "bad_request", "单文件超过 2MB 上限: "+hdr.Name, nil)
			return
		}
		total += int64(len(data))
		if total > maxProjectSize {
			errJSON(w, http.StatusBadRequest, "bad_request", "解压后总大小超过 10MB 上限", nil)
			return
		}
		if scope != "common" {
			newArchs[scope] = true
		}
		list = append(list, impFile{scope: scope, rel: rel, data: data})
	}
	if len(list) == 0 {
		errJSON(w, http.StatusBadRequest, "bad_request", "压缩包里没有文件", nil)
		return
	}
	var readmeData []byte
	for _, f := range list {
		if f.scope == "common" && f.rel == "readme.md" {
			readmeData = f.data
		}
	}
	if readmeData != nil {
		for _, ar := range a.projects.Archs(name) {
			newArchs[ar] = true
		}
		archs := make([]string, 0, len(newArchs))
		for k := range newArchs {
			archs = append(archs, k)
		}
		sort.Strings(archs)
		res := a.validateReadmeWithArchs(name, readmeData, archs)
		if !res.OK {
			errJSON(w, http.StatusBadRequest, "readme_invalid", "压缩包里的 common/readme.md 未通过格式校验，整个包未导入", res.Errors)
			return
		}
	}
	imported := make([]string, 0, len(list))
	for _, f := range list {
		if _, err := a.projects.WriteFile(name, f.scope, f.rel, f.data, ctx.User.Username); err != nil {
			errJSON(w, http.StatusBadRequest, "bad_request", f.scope+"/"+f.rel+": "+err.Error(), nil)
			return
		}
		imported = append(imported, f.scope+"/"+f.rel)
	}
	a.audit(ctx, r, "project_import", "ok", fmt.Sprintf("%s files=%d", name, len(imported)))
	okJSON(w, http.StatusOK, map[string]any{"imported": len(imported), "files": imported})
}

// ---------- env.example 解析与 .env 渲染 ----------

type EnvField struct {
	Key     string `json:"key"`
	Default string `json:"default"`
	Comment string `json:"comment"`
}

var envLineRe = regexp.MustCompile(`^([A-Za-z_][A-Za-z0-9_]*)=(.*)$`)

func parseEnvExample(content []byte) []EnvField {
	out := []EnvField{}
	lines := strings.Split(strings.ReplaceAll(string(content), "\r\n", "\n"), "\n")
	var comments []string
	for _, raw := range lines {
		l := strings.TrimSpace(raw)
		if l == "" {
			continue
		}
		if strings.HasPrefix(l, "#") {
			comments = append(comments, strings.TrimSpace(strings.TrimPrefix(l, "#")))
			continue
		}
		m := envLineRe.FindStringSubmatch(l)
		if m == nil {
			comments = nil
			continue
		}
		val := m[2]
		if len(val) >= 2 && ((val[0] == '"' && val[len(val)-1] == '"') || (val[0] == '\'' && val[len(val)-1] == '\'')) {
			val = val[1 : len(val)-1]
		}
		out = append(out, EnvField{Key: m[1], Default: val, Comment: strings.Join(comments, " ")})
		comments = nil
	}
	return out
}

func renderEnv(envExample string, values map[string]string) string {
	out := []string{}
	for _, raw := range strings.Split(strings.ReplaceAll(envExample, "\r\n", "\n"), "\n") {
		trim := strings.TrimSpace(raw)
		if m := envLineRe.FindStringSubmatch(trim); m != nil {
			key := m[1]
			val := m[2]
			if v, ok := values[key]; ok {
				val = v
			}
			out = append(out, key+"="+val)
		} else {
			out = append(out, raw)
		}
	}
	return strings.Join(out, "\n") + "\n"
}

// ---------- 部署命令生成 ----------

type deployFile struct {
	Path string
	Data []byte
}

type deployBundle struct {
	Files []deployFile
	Env   string
}

var deployRestartPolicies = map[string]bool{
	"unless-stopped": true,
	"always":         true,
	"on-failure":     true,
	"no":             true,
}

func b64Wrap(data []byte) string {
	s := base64.StdEncoding.EncodeToString(data)
	var sb strings.Builder
	for len(s) > 76 {
		sb.WriteString(s[:76])
		sb.WriteString("\n")
		s = s[76:]
	}
	sb.WriteString(s)
	return sb.String()
}

func writeBundleBlocks(sb *strings.Builder, b *deployBundle, indent string) {
	n := 0
	writeOne := func(path string, data []byte) {
		n++
		delim := fmt.Sprintf("RAEOF_%d", n)
		if i := strings.LastIndex(path, "/"); i > 0 {
			fmt.Fprintf(sb, "%smkdir -p '%s'\n", indent, path[:i])
		}
		fmt.Fprintf(sb, "%sbase64 -d > './%s' <<'%s'\n%s\n%s\n", indent, path, delim, b64Wrap(data), delim)
	}
	for _, f := range b.Files {
		writeOne(f.Path, f.Data)
	}
	if b.Env != "" {
		writeOne(".env", []byte(b.Env))
	}
}

func buildDeployScript(project, arch string, archs []string, bundles map[string]*deployBundle, restartPolicy string) string {
	var sb strings.Builder
	sb.WriteString("#!/bin/sh\n")
	sb.WriteString("# registry-admin 部署脚本（无状态生成，不落盘）\n")
	fmt.Fprintf(&sb, "# 项目: %s\n", project)
	if arch == "auto" {
		sb.WriteString("# 架构: auto（运行时按 uname -m 识别）\n")
	} else {
		fmt.Fprintf(&sb, "# 架构: %s\n", arch)
	}
	fmt.Fprintf(&sb, "# 容器重启策略: %s\n", restartPolicy)
	sb.WriteString("# 用法: 保存为 deploy.sh 后执行 sh deploy.sh；或在管理台复制自包含命令直接粘贴执行\n")
	sb.WriteString("set -eu\n\n")
	sb.WriteString("detect_arch() {\n  case \"$(uname -m)\" in\n    x86_64|amd64) echo amd64 ;;\n    armv7l|armv7) echo armv7 ;;\n    aarch64|arm64) echo arm64 ;;\n    *) echo unknown ;;\n  esac\n}\n\n")
	fmt.Fprintf(&sb, "DEPLOY_DIR=\"${DEPLOY_DIR:-/srv/%s}\"\n", project)
	if arch == "auto" {
		sb.WriteString("ARCH=\"${ARCH:-$(detect_arch)}\"\ncase \"$ARCH\" in\n")
		for _, a := range archs {
			fmt.Fprintf(&sb, "  %s) ;;\n", a)
		}
		fmt.Fprintf(&sb, "  *) echo \"错误：无法识别本机架构 $(uname -m)；这个项目可部署的架构: %s（可用 ARCH=amd64 这类环境变量指定）\" >&2; exit 1 ;;\nesac\n", strings.Join(archs, ", "))
	} else {
		fmt.Fprintf(&sb, "ARCH=\"%s\"\n", arch)
		sb.WriteString("ACTUAL=\"$(detect_arch)\"\nif [ \"$ACTUAL\" != \"unknown\" ] && [ \"$ACTUAL\" != \"$ARCH\" ]; then\n  echo \"警告：本机架构是 $ACTUAL，这个部署包是 $ARCH 的；5 秒后继续（Ctrl-C 取消）\" >&2\n  sleep 5\nfi\n")
	}
	sb.WriteString("\nmkdir -p \"$DEPLOY_DIR\"\ncd \"$DEPLOY_DIR\"\n")
	sb.WriteString("if [ -f .env ]; then\n  cp .env \".env.bak.$(date +%Y%m%d%H%M%S)\"\n  echo \"已备份旧的 .env\"\nfi\n\n")
	if arch == "auto" {
		sb.WriteString("write_files() {\n  case \"$1\" in\n")
		for _, a := range archs {
			fmt.Fprintf(&sb, "    %s)\n", a)
			writeBundleBlocks(&sb, bundles[a], "      ")
			sb.WriteString("      ;;\n")
		}
		sb.WriteString("  esac\n}\nwrite_files \"$ARCH\"\n")
	} else {
		writeBundleBlocks(&sb, bundles[arch], "")
	}
	sb.WriteString("\nif docker compose version >/dev/null 2>&1; then\n  DC=\"docker compose\"\nelif command -v docker-compose >/dev/null 2>&1; then\n  DC=\"docker-compose\"\nelse\n  echo \"错误：目标机没有 docker compose 或 docker-compose，请先安装 Docker\" >&2\n  exit 1\nfi\n")
	sb.WriteString("echo \"==> $DC pull\"\n$DC pull\n")
	sb.WriteString("echo \"==> $DC up -d\"\n$DC up -d\n")
	fmt.Fprintf(&sb, "IDS=\"$($DC ps -q)\"\nif [ -n \"$IDS\" ]; then\n  echo \"==> docker update --restart=%s\"\n  docker update --restart=%s $IDS\n  echo \"容器重启策略已设为 %s\"\nelse\n  echo \"警告：未找到已创建的容器，未设置重启策略 %s\" >&2\nfi\n", restartPolicy, restartPolicy, restartPolicy, restartPolicy)
	fmt.Fprintf(&sb, "echo \"部署完成：%s 已在 $DEPLOY_DIR 启动\"\n", project)
	return sb.String()
}

func deployScriptCommand(script string) string {
	// base64 仅含 A-Za-z0-9+/=，单引号包裹对 sh 安全；脚本本体不落盘。
	return "printf '%s' '" + base64.StdEncoding.EncodeToString([]byte(script)) + "' | base64 -d | sh"
}

func (a *App) createDeploy(w http.ResponseWriter, r *http.Request, ctx *AuthCtx, public bool) {
	if public && !a.cfg.AllowAnonDeploy && ctx == nil {
		errJSON(w, http.StatusUnauthorized, "unauthorized", "未开放匿名部署，请先登录", nil)
		return
	}
	name := pathProjectName(r)
	if validName(name) != nil || !a.projects.Exists(name) {
		errJSON(w, http.StatusNotFound, "not_found", "项目不存在", nil)
		return
	}
	pp, _, _ := a.projectPublic(name)
	if !pp.Published && (ctx == nil || (ctx.User.Role != "admin" && !a.canManageProject(ctx.User, name))) {
		errJSON(w, http.StatusNotFound, "not_found", "项目不存在或未发布", nil)
		return
	}
	var req struct {
		Arch          string            `json:"arch"`
		Values        map[string]string `json:"values"`
		RestartPolicy string            `json:"restart_policy"`
	}
	if r.Body != nil {
		body, _ := io.ReadAll(io.LimitReader(r.Body, 1<<20))
		if len(strings.TrimSpace(string(body))) > 0 {
			if err := json.Unmarshal(body, &req); err != nil {
				errJSON(w, http.StatusBadRequest, "bad_request", "JSON 解析失败", nil)
				return
			}
		}
	}
	req.Arch = strings.TrimSpace(req.Arch)
	if req.Arch == "" {
		req.Arch = "auto"
	}
	req.RestartPolicy = strings.TrimSpace(req.RestartPolicy)
	if req.RestartPolicy == "" {
		req.RestartPolicy = "unless-stopped"
	}
	if !deployRestartPolicies[req.RestartPolicy] {
		errJSON(w, http.StatusBadRequest, "bad_request", "restart_policy 只能是 unless-stopped / always / on-failure / no", nil)
		return
	}
	if len(pp.DeployArchs) == 0 {
		errJSON(w, http.StatusBadRequest, "not_deployable", "这个项目还没有任何架构上传 docker-compose.yml，无法生成部署命令", nil)
		return
	}
	archSet := map[string]bool{}
	for _, ar := range pp.DeployArchs {
		archSet[ar] = true
	}
	var archsToUse []string
	if req.Arch == "auto" {
		archsToUse = append([]string{}, pp.DeployArchs...)
	} else if archSet[req.Arch] {
		archsToUse = []string{req.Arch}
	} else {
		errJSON(w, http.StatusBadRequest, "not_deployable", fmt.Sprintf("架构 %s 不可部署（该架构目录下缺少 docker-compose.yml）；可部署: %s", req.Arch, strings.Join(pp.DeployArchs, ", ")), nil)
		return
	}
	allowed := map[string]bool{}
	archSeen := map[string]bool{}
	for _, ar := range archsToUse {
		if b, err := a.projects.ReadFile(name, ar, "env.example"); err == nil {
			for _, f := range parseEnvExample(b) {
				allowed[f.Key] = true
				archSeen[ar] = true
			}
		}
	}
	for k, v := range req.Values {
		if !allowed[k] {
			errJSON(w, http.StatusBadRequest, "bad_request", "未知的配置项: "+k+"（只接受所选架构 env.example 里声明的变量）", nil)
			return
		}
		if len(v) > 4096 || strings.ContainsAny(v, "\r\n") {
			errJSON(w, http.StatusBadRequest, "bad_request", "配置项 "+k+" 的值不合法（不能含换行，最长 4096 字符）", nil)
			return
		}
	}
	bundles := map[string]*deployBundle{}
	for _, ar := range archsToUse {
		b := &deployBundle{}
		// common 文件先写，架构文件后写（同名时架构文件覆盖）
		for _, f := range a.projects.ListFiles(name) {
			if f.Scope != "common" && f.Scope != ar {
				continue
			}
			data, err := a.projects.ReadFile(name, f.Scope, f.Path)
			if err != nil {
				continue
			}
			b.Files = append(b.Files, deployFile{Path: f.Path, Data: data})
		}
		if archSeen[ar] {
			if envBytes, err := a.projects.ReadFile(name, ar, "env.example"); err == nil {
				b.Env = renderEnv(string(envBytes), req.Values)
			}
		}
		bundles[ar] = b
	}
	script := buildDeployScript(name, req.Arch, archsToUse, bundles, req.RestartPolicy)
	cmd := deployScriptCommand(script)
	safeName := strings.ReplaceAll(name, "/", "-")
	filename := safeName + "-deploy.sh"
	a.audit(ctx, r, "deploy_command", "ok", fmt.Sprintf("project=%s arch=%s restart_policy=%s script_bytes=%d", name, req.Arch, req.RestartPolicy, len(script)))
	okJSON(w, http.StatusOK, map[string]any{
		"project": name, "arch": req.Arch, "restart_policy": req.RestartPolicy,
		"command": cmd, "script": script, "filename": filename, "size": len(script),
	})
}

func (a *App) handleAuthDeployCommand(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	a.createDeploy(w, r, ctx, false)
}

func (a *App) handlePublicDeployCommand(w http.ResponseWriter, r *http.Request) {
	var ctx *AuthCtx
	if c, ok := a.authCtx(r); ok {
		if c.Kind == "session" && !csrfOK(r) {
			errJSON(w, http.StatusForbidden, "forbidden", "CSRF 校验失败", nil)
			return
		}
		if c.Kind == "token" && c.Token.Scope == "read" {
			errJSON(w, http.StatusForbidden, "forbidden", "该令牌只有只读权限", nil)
			return
		}
		ctx = c
	}
	a.createDeploy(w, r, ctx, true)
}
