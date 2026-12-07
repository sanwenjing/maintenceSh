package main

import (
	"regexp"
	"strings"
)

// 和后台 hostadd.php 的 config 结构一一对应（契约 §3.1）
type serverCfg struct {
	Addr  string `json:"addr"`
	Port  int    `json:"port"`
	Token string `json:"token"`
	TLS   int    `json:"tls"`
}

type proxyCfg struct {
	Name       string `json:"name"`
	Type       string `json:"type"`
	LocalIP    string `json:"local_ip"`
	LocalPort  int    `json:"local_port"`
	RemotePort int    `json:"remote_port"`
}

type desired struct {
	Server  serverCfg  `json:"server"`
	Proxies []proxyCfg `json:"proxies"`
}

// frp 允许多字符集，这里收紧一点：出现奇怪字符说明上游有问题，宁可不生效
var proxyNameRe = regexp.MustCompile(`^[A-Za-z0-9_.-]{1,64}$`)

func validate(d *desired) error {
	if d.Server.Addr == "" {
		return errf("server.addr 为空")
	}
	if d.Server.Port <= 0 || d.Server.Port > 65535 {
		return errf("server.port 越界: %d", d.Server.Port)
	}
	if strings.ContainsAny(d.Server.Token, "\r\n") {
		return errf("server.token 含换行")
	}
	seen := make(map[string]bool, len(d.Proxies))
	for i := range d.Proxies {
		p := &d.Proxies[i]
		p.Name = strings.TrimSpace(p.Name)
		if !proxyNameRe.MatchString(p.Name) {
			return errf("隧道名非法: %q", p.Name)
		}
		if seen[p.Name] {
			return errf("隧道名重复: %s", p.Name)
		}
		seen[p.Name] = true
		if p.Type == "" {
			p.Type = "tcp"
		}
		if p.Type != "tcp" && p.Type != "udp" {
			return errf("不支持的隧道类型: %s", p.Type)
		}
		if p.LocalIP == "" {
			p.LocalIP = "127.0.0.1"
		}
		if p.LocalPort <= 0 || p.LocalPort > 65535 {
			return errf("隧道 %s 的 local_port 越界: %d", p.Name, p.LocalPort)
		}
		if p.RemotePort <= 0 || p.RemotePort > 65535 {
			return errf("隧道 %s 的 remote_port 越界: %d", p.Name, p.RemotePort)
		}
	}
	return nil
}

// renderTOML 生成整份配置。注意 TOML 的层级规则：
// 根级键必须在所有 [[proxies]] 之前，否则会被归到上一个数组表里。
func renderTOML(d desired, o options) string {
	var b strings.Builder
	b.WriteString("# 本文件由 frpc-agent 生成，中心下发后会被整份覆盖，手改无效\n")
	b.WriteString("# 隧道定义以这里为唯一来源（不启用 store 段，避免两份配置打架）\n\n")

	b.WriteString("serverAddr = " + quoteTOML(d.Server.Addr) + "\n")
	b.WriteString("serverPort = " + itoa(d.Server.Port) + "\n\n")

	b.WriteString("# token 走文件，配置文件可以给人看\n")
	b.WriteString("auth.tokenSource.type = \"file\"\n")
	b.WriteString("auth.tokenSource.file.path = \"/data/token\"\n\n")

	b.WriteString("log.to = \"/data/logs/frpc.log\"\n")
	b.WriteString("log.level = " + quoteTOML(o.logLevel) + "\n")
	b.WriteString("log.maxDays = 7\n\n")

	b.WriteString("webServer.addr = \"127.0.0.1\"\n")
	b.WriteString("webServer.port = " + itoa(o.webPort) + "\n")
	b.WriteString("webServer.user = \"\"\n")
	b.WriteString("webServer.password = \"\"\n\n")

	b.WriteString("transport.tls.enable = " + boolTOML(d.Server.TLS != 0) + "\n")

	for _, p := range d.Proxies {
		b.WriteString("\n[[proxies]]\n")
		b.WriteString("name = " + quoteTOML(p.Name) + "\n")
		b.WriteString("type = " + quoteTOML(p.Type) + "\n")
		b.WriteString("localIP = " + quoteTOML(p.LocalIP) + "\n")
		b.WriteString("localPort = " + itoa(p.LocalPort) + "\n")
		b.WriteString("remotePort = " + itoa(p.RemotePort) + "\n")
	}
	return b.String()
}

func boolTOML(v bool) string {
	if v {
		return "true"
	}
	return "false"
}
