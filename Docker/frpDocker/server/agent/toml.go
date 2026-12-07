package main

import (
	"fmt"
	"os"
	"strconv"
	"strings"
)

// conf 是 /data/frps.toml 的"按行编辑"视图。
// 不引入 toml 库（内网不通 proxy.golang.org，只能用标准库），只认我们关心的几个键，
// 其余行原样保留 —— 打包端往里写什么（dashboard 账号、日志级别）都不会被冲掉。
type conf struct {
	path string
	lines []string

	BindPort   int
	DashPort   int
	DashUser   string
	DashPass   string
	Token      string
	AllowPorts string // "16000-16019"，解析不到为空
	TLSForce   bool
}

func loadConf(path string) (*conf, error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	c := &conf{path: path, lines: strings.Split(strings.ReplaceAll(string(raw), "\r\n", "\n"), "\n")}
	c.parse()
	return c, nil
}

func (c *conf) parse() {
	c.BindPort, c.DashPort = 0, 0
	c.DashUser, c.DashPass, c.Token, c.AllowPorts, c.TLSForce = "", "", "", "", false

	for i := 0; i < len(c.lines); i++ {
		line := strings.TrimSpace(c.lines[i])
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		k, v, ok := splitKV(line)
		if !ok {
			continue
		}
		switch k {
		case "bindPort":
			c.BindPort = atoi(unquote(v))
		case "webServer.port":
			c.DashPort = atoi(unquote(v))
		case "webServer.user":
			c.DashUser = unquote(v)
		case "webServer.password":
			c.DashPass = unquote(v)
		case "auth.token":
			c.Token = unquote(v)
		case "transport.tls.force":
			c.TLSForce = unquote(v) == "true"
		case "allowPorts":
			// 可能是单行，也可能跨行；把括号配平的整段吃掉
			seg := v
			depth := bracketDelta(seg)
			j := i
			for depth > 0 && j+1 < len(c.lines) {
				j++
				seg += " " + strings.TrimSpace(c.lines[j])
				depth += bracketDelta(c.lines[j])
			}
			i = j
			c.AllowPorts = parseAllowPorts(seg)
		}
	}
}

func splitKV(line string) (string, string, bool) {
	i := strings.Index(line, "=")
	if i <= 0 {
		return "", "", false
	}
	return strings.TrimSpace(line[:i]), strings.TrimSpace(line[i+1:]), true
}

func unquote(v string) string {
	v = strings.TrimSpace(v)
	if len(v) >= 2 && (v[0] == '"' || v[0] == '\'') && v[len(v)-1] == v[0] {
		inner := v[1 : len(v)-1]
		inner = strings.ReplaceAll(inner, `\"`, `"`)
		return strings.ReplaceAll(inner, `\\`, `\`)
	}
	return v
}

func bracketDelta(s string) int {
	d := 0
	for _, r := range s {
		switch r {
		case '[':
			d++
		case ']':
			d--
		}
	}
	return d
}

// parseAllowPorts 从 `[{ start = 16000, end = 16019 }]` 里抠出 "16000-16019"
func parseAllowPorts(seg string) string {
	nums := make([]int, 0, 4)
	cur := ""
	for _, r := range seg {
		if r >= '0' && r <= '9' {
			cur += string(r)
			continue
		}
		if cur != "" {
			n, _ := strconv.Atoi(cur)
			nums = append(nums, n)
			cur = ""
		}
	}
	if cur != "" {
		if n, err := strconv.Atoi(cur); err == nil {
			nums = append(nums, n)
		}
	}
	if len(nums) == 0 {
		return ""
	}
	if len(nums) == 1 {
		return fmt.Sprintf("%d", nums[0])
	}
	return fmt.Sprintf("%d-%d", nums[0], nums[1])
}

// indexOfKey：返回第一条以 key = 开头的行的下标，没有返回 -1
func (c *conf) indexOfKey(key string) int {
	for i, ln := range c.lines {
		k, _, ok := splitKV(strings.TrimSpace(ln))
		if ok && k == key {
			return i
		}
	}
	return -1
}

// insertAt：插在下标 i 之后；i<0 时放在文件开头（跳过开头的注释块之后由调用方保证）
func (c *conf) insertAfter(i int, add ...string) {
	if i < 0 {
		c.lines = append(add, c.lines...)
		return
	}
	out := make([]string, 0, len(c.lines)+len(add))
	out = append(out, c.lines[:i+1]...)
	out = append(out, add...)
	out = append(out, c.lines[i+1:]...)
	c.lines = out
}

// setToken：把内联 auth.token 换成 tokenSource 文件形式，统一成一种来源
func (c *conf) setToken(tok string) {
	keep := make([]string, 0, len(c.lines))
	for _, ln := range c.lines {
		k, _, ok := splitKV(strings.TrimSpace(ln))
		if ok && strings.HasPrefix(k, "auth.") {
			continue
		}
		keep = append(keep, ln)
	}
	c.lines = keep

	anchor := c.indexOfKey("bindPort")
	if anchor < 0 {
		anchor = c.indexOfKey("bindAddr")
	}
	c.insertAfter(anchor,
		"auth.tokenSource.type = \"file\"",
		"auth.tokenSource.file.path = \"/data/token\"")
	c.Token = tok
}

// setAllowPorts：替换整段 allowPorts（可能是多行），统一写成单行
func (c *conf) setAllowPorts(start, end int) {
	keep := make([]string, 0, len(c.lines))
	depth := -1
	for _, ln := range c.lines {
		if depth >= 0 { // 正在跳过旧的多行数组
			depth += bracketDelta(ln)
			if depth <= 0 {
				depth = -1
			}
			continue
		}
		k, v, ok := splitKV(strings.TrimSpace(ln))
		if ok && k == "allowPorts" {
			d := bracketDelta(v)
			if d > 0 {
				depth = d // 跨行，继续吞
			}
			continue
		}
		keep = append(keep, ln)
	}
	c.lines = keep

	anchor := c.indexOfKey("bindPort")
	if anchor < 0 {
		anchor = c.indexOfKey("bindAddr")
	}
	c.insertAfter(anchor, fmt.Sprintf("allowPorts = [{ start = %d, end = %d }]", start, end))
	c.AllowPorts = fmt.Sprintf("%d-%d", start, end)
}

// setTLSForce
func (c *conf) setTLSForce(v bool) {
	val := "false"
	if v {
		val = "true"
	}
	if i := c.indexOfKey("transport.tls.force"); i >= 0 {
		c.lines[i] = "transport.tls.force = " + val
		c.TLSForce = v
		return
	}
	anchor := c.indexOfKey("bindPort")
	c.insertAfter(anchor, "transport.tls.force = "+val)
	c.TLSForce = v
}

func (c *conf) bytes() []byte {
	return []byte(strings.Join(c.lines, "\n"))
}

func (c *conf) save() error {
	return writeAtomic(c.path, c.bytes(), 0o644)
}
