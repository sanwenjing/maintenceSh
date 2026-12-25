package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"
)

// pathProjectName 取路径里的项目名；Go ServeMux 会把 {name} 中的 %2F 解码回 /（如 alice%2Fnotes → alice/notes）。
func pathProjectName(r *http.Request) string {
	if n := r.PathValue("name"); n != "" {
		return n
	}
	owner, project := r.PathValue("owner"), r.PathValue("project")
	if owner != "" && project != "" {
		return owner + "/" + project
	}
	return ""
}

func (a *App) projectOwner(name string) string {
	owner := a.projects.Meta(name).Owner
	if owner == "" {
		return "admin"
	}
	return owner
}

// canManageProject：admin 可管理所有项目；普通用户只能管理 owner 为自己、且位于自己命名空间下的项目。
func (a *App) canManageProject(u *User, name string) bool {
	if u == nil || validName(name) != nil {
		return false
	}
	if u.Role == "admin" {
		return true
	}
	if !strings.HasPrefix(name, u.Username+"/") {
		return false
	}
	return a.projectOwner(name) == u.Username
}

// canWriteProject：允许对尚不存在的项目做首次上传/导入（admin 任意合法名；普通用户仅自己命名空间）。
// 对已存在项目，普通用户还必须是 owner。
func (a *App) canWriteProject(u *User, name string) bool {
	if u == nil || validName(name) != nil {
		return false
	}
	if u.Role == "admin" {
		return true
	}
	if !strings.HasPrefix(name, u.Username+"/") {
		return false
	}
	if a.projects.Exists(name) && a.projectOwner(name) != u.Username {
		return false
	}
	return true
}

// ---------- 新建项目 / 我的项目 ----------

func (a *App) handleProjectCreate(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	var req struct {
		Name string `json:"name"`
	}
	if err := json.NewDecoder(io.LimitReader(r.Body, 4096)).Decode(&req); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", "请求 JSON 解析失败: "+err.Error(), nil)
		return
	}
	name := strings.TrimSpace(req.Name)
	if name == "" {
		errJSON(w, http.StatusBadRequest, "bad_request", "缺少项目名", nil)
		return
	}
	if ctx.User.Role != "admin" {
		if strings.Contains(name, "/") {
			if err := validName(name); err != nil {
				errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
				return
			}
			if !strings.HasPrefix(name, ctx.User.Username+"/") {
				errJSON(w, http.StatusForbidden, "forbidden", "普通用户只能在 <用户名>/ 命名空间下创建项目", nil)
				return
			}
		} else {
			name = ctx.User.Username + "/" + name
		}
		if err := validName(name); err != nil {
			errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
			return
		}
	} else if err := validName(name); err != nil {
		errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
		return
	}
	if err := a.projects.Ensure(name, ctx.User.Username); err != nil {
		if strings.Contains(err.Error(), "已存在") {
			errJSON(w, http.StatusConflict, "conflict", "项目已存在: "+name, nil)
			return
		}
		errJSON(w, http.StatusBadRequest, "bad_request", err.Error(), nil)
		return
	}
	a.audit(ctx, r, "project_create", "ok", fmt.Sprintf("project=%s owner=%s", name, ctx.User.Username))
	okJSON(w, http.StatusCreated, map[string]any{
		"project": name, "owner": ctx.User.Username,
	})
}

func (a *App) handleMyProjects(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	idx, _ := a.idx.Get()
	out := []*PublicProject{}
	for _, name := range a.projects.ListNames() {
		if a.projectOwner(name) != ctx.User.Username {
			continue
		}
		// admin 的历史单段项目（默认 owner=admin）不塞进「我的项目」，统一从首页「全部项目」管理；
		// 这里只列 admin 自己命名空间下的新项目。
		if ctx.User.Role == "admin" && !strings.HasPrefix(name, ctx.User.Username+"/") {
			continue
		}
		pp, _, _ := a.projectPublic(name)
		pp.CanManage = true
		applyRepoFields(pp, idx, a.disc, ctx.User.Username)
		out = append(out, pp)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Name < out[j].Name })
	okJSON(w, http.StatusOK, map[string]any{"projects": out, "total": len(out)})
}

// ---------- 删除项目（预览 / 级联删除） ----------

func (a *App) projectImageInfo(ctx context.Context, name string) (tags []string, sizeBytes int64, err error) {
	tags, err = a.listTags(ctx, name)
	if tags == nil {
		tags = []string{}
	}
	if idx, ierr := a.idx.Get(); ierr == nil {
		for _, ri := range idx.Repos {
			if ri.Name == name {
				sizeBytes = ri.Size
				break
			}
		}
	}
	return tags, sizeBytes, err
}

func (a *App) handleProjectDeletePreview(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	name := pathProjectName(r)
	if validName(name) != nil || !a.projects.Exists(name) {
		errJSON(w, http.StatusNotFound, "not_found", "项目不存在", nil)
		return
	}
	if !a.canManageProject(ctx.User, name) {
		errJSON(w, http.StatusForbidden, "forbidden", "只能删除自己的项目", nil)
		return
	}
	files := a.projects.ListFiles(name)
	var docBytes int64
	fileItems := make([]map[string]any, 0, len(files))
	for _, f := range files {
		docBytes += f.Size
		fileItems = append(fileItems, map[string]any{"scope": f.Scope, "path": f.Path, "size": f.Size})
	}
	ctxBg, cancel := context.WithTimeout(r.Context(), 30*time.Second)
	defer cancel()
	tags, sizeBytes, terr := a.projectImageInfo(ctxBg, name)
	repoDir, derr := a.repoStorageDir(name)
	_, statErr := os.Stat(repoDir)
	repoDirExists := derr == nil && statErr == nil

	resp := map[string]any{
		"project": name,
		"owner":   a.projectOwner(name),
		"files": map[string]any{
			"count": len(files), "bytes": docBytes, "items": fileItems,
		},
		"image": map[string]any{
			"repo": name, "tag_count": len(tags), "tags": tags,
			"size_bytes": sizeBytes, "repo_dir_exists": repoDirExists,
		},
		"gc_running": a.gc.Running(),
		"can_delete": !a.gc.Running(),
	}
	if terr != nil {
		resp["image_warning"] = "读取 registry tag 失败: " + terr.Error()
	}
	okJSON(w, http.StatusOK, resp)
}

func (a *App) manifestRevisionDigests(repo string) []string {
	dir, err := a.repoStorageDir(repo)
	if err != nil {
		return nil
	}
	revRoot := filepath.Join(dir, "_manifests", "revisions", "sha256")
	ents, err := os.ReadDir(revRoot)
	if err != nil {
		return nil
	}
	out := []string{}
	for _, e := range ents {
		if e.IsDir() && len(e.Name()) == 64 {
			out = append(out, "sha256:"+e.Name())
		}
	}
	sort.Strings(out)
	return out
}

func (a *App) deleteManifestByDigest(ctx context.Context, repo, digest string) error {
	code, _, body, err := a.regCall(ctx, "DELETE", repo, "/v2/"+repo+"/manifests/"+url.PathEscape(digest), nil, nil)
	if err != nil {
		return err
	}
	if code == http.StatusAccepted || code == http.StatusOK || code == http.StatusNotFound {
		return nil
	}
	return fmt.Errorf("DELETE manifest %s@%s -> HTTP %d %s", repo, digest, code, respSnippet(body))
}

// deleteRepoAllTags 删除同名 registry 仓库的全部 tag、manifest 以及未打 tag 的 revision。
func (a *App) deleteRepoAllTags(ctx context.Context, repo string) (deletedTags, deletedManifests int, errs []string) {
	tags, err := a.listTags(ctx, repo)
	if err != nil {
		return 0, 0, []string{"读取 tag 列表失败: " + err.Error()}
	}
	digestToTags := map[string][]string{}
	tagDigests := map[string]bool{}
	for _, t := range tags {
		d, herr := a.headManifest(ctx, repo, t)
		if herr != nil {
			errs = append(errs, fmt.Sprintf("读取 tag %s 失败: %v", t, herr))
			continue
		}
		digestToTags[d] = append(digestToTags[d], t)
		tagDigests[d] = true
	}
	if len(errs) > 0 {
		return 0, 0, errs
	}
	digests := make([]string, 0, len(tagDigests))
	for d := range tagDigests {
		digests = append(digests, d)
	}
	for _, d := range a.manifestRevisionDigests(repo) {
		if !tagDigests[d] {
			digests = append(digests, d)
		}
	}
	sort.Strings(digests)
	for _, d := range digests {
		if err := a.deleteManifestByDigest(ctx, repo, d); err != nil {
			errs = append(errs, err.Error())
			continue
		}
		deletedManifests++
		if ts, ok := digestToTags[d]; ok {
			deletedTags += len(ts)
		}
	}
	// 若删除 tag 后仍有残留 revision 目录，再补删一轮
	for _, d := range a.manifestRevisionDigests(repo) {
		if err := a.deleteManifestByDigest(ctx, repo, d); err != nil {
			errs = append(errs, err.Error())
			continue
		}
	}
	return deletedTags, deletedManifests, errs
}

func (a *App) handleProjectDelete(w http.ResponseWriter, r *http.Request, ctx *AuthCtx) {
	name := pathProjectName(r)
	if validName(name) != nil || !a.projects.Exists(name) {
		errJSON(w, http.StatusNotFound, "not_found", "项目不存在", nil)
		return
	}
	if !a.canManageProject(ctx.User, name) {
		errJSON(w, http.StatusForbidden, "forbidden", "只能删除自己的项目", nil)
		return
	}
	if a.gc.Running() {
		errJSON(w, http.StatusConflict, "conflict", "垃圾回收进行中，请等它结束后再删除项目", nil)
		return
	}
	a.opMu.Lock()
	defer a.opMu.Unlock()
	if a.gc.Running() {
		errJSON(w, http.StatusConflict, "conflict", "垃圾回收进行中，请等它结束后再删除项目", nil)
		return
	}
	if !a.projects.Exists(name) {
		errJSON(w, http.StatusNotFound, "not_found", "项目不存在", nil)
		return
	}

	ctxBg, cancel := context.WithTimeout(context.Background(), 180*time.Second)
	defer cancel()

	tagsBefore, _ := a.listTags(ctxBg, name)
	deletedTags, deletedManifests, errs := a.deleteRepoAllTags(ctxBg, name)
	if len(errs) > 0 {
		a.idx.Invalidate()
		a.gc.storageInvalidate()
		errJSON(w, http.StatusBadGateway, "registry_error", "删除同名镜像仓库失败，项目文档未删除: "+strings.Join(errs, "; "), map[string]any{
			"project": name, "tags_deleted": deletedTags, "manifests_deleted": deletedManifests,
		})
		return
	}

	files := a.projects.ListFiles(name)
	var docBytes int64
	for _, f := range files {
		docBytes += f.Size
	}
	if err := a.projects.DeleteProject(name); err != nil {
		errJSON(w, http.StatusInternalServerError, "internal", "删除项目目录失败: "+err.Error(), nil)
		return
	}

	repoRemoved := false
	cleanupMsg := ""
	repoDir, derr := a.repoStorageDir(name)
	if derr == nil {
		if _, statErr := os.Stat(repoDir); statErr == nil {
			cresp, cerr := a.cleanupEmptyRepos(ctxBg, []string{name}, false)
			if cerr != nil {
				cleanupMsg = "清理空仓库目录失败: " + cerr.Error()
			} else if len(cresp.Results) > 0 {
				res := cresp.Results[0]
				if res.Action == "deleted" {
					repoRemoved = true
				} else if res.Action != "not_found" {
					cleanupMsg = res.Message
				}
			}
		}
	}

	gcStarted := false
	if deletedManifests > 0 {
		gcStarted = a.gc.Start(true)
	}
	a.idx.Invalidate()
	a.gc.storageInvalidate()
	a.audit(ctx, r, "project_delete", "ok", fmt.Sprintf("project=%s owner=%s files=%d tags=%d manifests=%d repo_removed=%v gc=%v", name, a.projectOwner(name), len(files), deletedTags, deletedManifests, repoRemoved, gcStarted))
	out := map[string]any{
		"project": name, "deleted": true,
		"files_deleted": len(files), "doc_bytes": docBytes,
		"tags_deleted": deletedTags, "manifests_deleted": deletedManifests,
		"repo_removed": repoRemoved, "gc_started": gcStarted,
	}
	if len(tagsBefore) > 0 {
		out["tags_before"] = len(tagsBefore)
	}
	if cleanupMsg != "" {
		out["cleanup_message"] = cleanupMsg
	}
	okJSON(w, http.StatusOK, out)
}