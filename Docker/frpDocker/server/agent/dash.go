package main

import (
	"encoding/json"
	"io"
	"net/http"
	"time"
)

// dash 是容器内 127.0.0.1:7500 的只读客户端（basic auth）。
// 实测：/api/serverinfo 直接给 version 与 allowPortsStr；代理列表多包一层 {"proxies":[...]}。
type dash struct {
	port int
	user string
	pass string
}

type serverInfo struct {
	Version       string `json:"version"`
	BindPort      int    `json:"bindPort"`
	AllowPortsStr string `json:"allowPortsStr"`
	ClientCounts  int    `json:"clientCounts"`
}

// 实测结构（0.69.1）：remotePort 嵌在 conf 里，状态词是 online（不是 running）
// {"proxies":[{"name":"sip","conf":{"type":"tcp","remotePort":16001,...},"status":"online",...}]}
type proxyInfo struct {
	Name   string `json:"name"`
	Status string `json:"status"`
	Conf   struct {
		Type       string `json:"type"`
		LocalIP    string `json:"localIP"`
		RemotePort int    `json:"remotePort"`
	} `json:"conf"`
	ClientID string `json:"clientID"`
	Conns    int    `json:"curConns"`
}

func (d dash) get(path string, out interface{}) error {
	req, err := http.NewRequest("GET", "http://127.0.0.1:"+itoa(d.port)+path, nil)
	if err != nil {
		return err
	}
	if d.user != "" || d.pass != "" {
		req.SetBasicAuth(d.user, d.pass)
	}
	hc := &http.Client{Timeout: 5 * time.Second}
	resp, err := hc.Do(req)
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return err
	}
	if resp.StatusCode != http.StatusOK {
		return errf("dashboard %s 返回 %d", path, resp.StatusCode)
	}
	return json.Unmarshal(body, out)
}

func (d dash) info() (serverInfo, error) {
	var si serverInfo
	err := d.get("/api/serverinfo", &si)
	return si, err
}

func (d dash) proxies() ([]proxyInfo, error) {
	var wrap struct {
		Proxies []proxyInfo `json:"proxies"`
	}
	if err := d.get("/api/proxy/tcp", &wrap); err != nil {
		return nil, err
	}
	return wrap.Proxies, nil
}
