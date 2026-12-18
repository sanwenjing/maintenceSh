// build.json：构建期写进镜像的"交付物身份证"。
//
// 为什么不在运行时猜 tag：容器里看不到自己被谁 tag 成什么，
// 猜出来一定是错的（同一个 digest 可能挂着三个名字）。
//
// 所以构镜像时把规范名写死进文件，agent 只读不猜。
// 文件不存在 / 解析失败 → 所有字段留空字符串，心跳照常发，
// 绝不填 "unknown"（后台会误以为版本就叫 unknown）。
package main

import (
	"encoding/json"
	"log"
	"os"
	"strings"
	"sync"
)

// buildInfoPath 允许测试指向临时文件；生产固定 /etc/frp/build.json
func buildInfoPath() string {
	if p := strings.TrimSpace(os.Getenv("FRP_BUILD_INFO")); p != "" {
		return p
	}
	return "/etc/frp/build.json"
}

type buildInfo struct {
	Agent        string `json:"agent"`
	Frp          string `json:"frpc"`
	Image        string `json:"image"`
	ImageVersion string `json:"image_version"`
	BuildCommit  string `json:"build_commit"`
	BuiltAt      string `json:"built_at"`
	// Arch 是镜像变体的架构标记（amd64 / armv7）。后台按它给不同架构的机器
	// 选升级候选；老版本的 build.json 没有这一项，读出来是空串。
	Arch string `json:"arch"`
}

var (
	biOnce  sync.Once
	biCache buildInfo
)

// loadBuildInfo 只读一次：镜像内文件不会变，60 秒重读一遍没有意义。
func loadBuildInfo() buildInfo {
	biOnce.Do(func() {
		path := buildInfoPath()
		raw, err := os.ReadFile(path)
		if err != nil {
			log.Printf("[!] 读不到 %s（版本/镜像字段留空）：%v", path, err)
			return
		}
		var bi buildInfo
		if err := json.Unmarshal(raw, &bi); err != nil {
			log.Printf("[!] %s 不是合法 JSON（版本/镜像字段留空）：%v", path, err)
			return
		}
		biCache = buildInfo{
			Agent:        strings.TrimSpace(bi.Agent),
			Frp:          strings.TrimSpace(bi.Frp),
			Image:        strings.TrimSpace(bi.Image),
			ImageVersion: strings.TrimSpace(bi.ImageVersion),
			BuildCommit:  strings.TrimSpace(bi.BuildCommit),
			BuiltAt:      strings.TrimSpace(bi.BuiltAt),
			Arch:         strings.TrimSpace(bi.Arch),
		}
	})
	return biCache
}

// resetBuildInfoCache 只给测试用（同一个进程里换文件重读）
func resetBuildInfoCache() {
	biOnce = sync.Once{}
	biCache = buildInfo{}
}
