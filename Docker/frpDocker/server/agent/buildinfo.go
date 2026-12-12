// build.json：构建期写进镜像的"交付物身份证"（frps 版）。
//
// 容器里看不到自己被 tag 成什么，所以镜像引用只能在构建期写死；
// 文件缺失或解析失败时字段留空字符串，心跳照常，绝不填 "unknown"。
package main

import (
	"encoding/json"
	"log"
	"os"
	"strings"
	"sync"
)

func buildInfoPath() string {
	if p := strings.TrimSpace(os.Getenv("FRPS_BUILD_INFO")); p != "" {
		return p
	}
	return "/etc/frp/build.json"
}

type buildInfo struct {
	Agent        string `json:"agent"`
	Frp          string `json:"frps"`
	Image        string `json:"image"`
	ImageVersion string `json:"image_version"`
	BuildCommit  string `json:"build_commit"`
	BuiltAt      string `json:"built_at"`
}

var (
	biOnce  sync.Once
	biCache buildInfo
)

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
		}
	})
	return biCache
}
