package main

import (
	"encoding/json"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

type logReq struct {
	Token  string `json:"token"`
	Cursor string `json:"cursor"`
	Limit  int    `json:"limit"`
}

// 对应 hostadd.php 的 apikey_out() envelope；未知字段一律忽略
type apiResp struct {
	Success    int      `json:"success"`
	Msg        string   `json:"msg"`
	Code       int      `json:"code"`
	Rev        int      `json:"rev"`
	Config     *desired `json:"config"`
	Actions    []string `json:"actions"`
	LogRequest *logReq  `json:"log_request"`
	Revoked    int      `json:"revoked"`
}

type apiClient struct {
	url string
	key string
	hc  *http.Client
}

func newAPIClient(u, k string) *apiClient {
	return &apiClient{url: u, key: k, hc: &http.Client{Timeout: 20 * time.Second}}
}

func (c *apiClient) post(v url.Values) (*apiResp, error) {
	req, err := http.NewRequest("POST", c.url, strings.NewReader(v.Encode()))
	if err != nil {
		return nil, err
	}
	req.Header.Set("X-Api-Key", c.key)
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")

	resp, err := c.hc.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()

	body, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return nil, err
	}
	var out apiResp
	if err := json.Unmarshal(body, &out); err != nil {
		return nil, errf("HTTP %d 但响应不是 JSON: %.160s", resp.StatusCode, string(body))
	}
	if out.Code == 0 && resp.StatusCode >= 400 {
		out.Code = resp.StatusCode
	}
	return &out, nil
}

func (c *apiClient) state(fields map[string]string) (*apiResp, error) {
	v := url.Values{"action": {"frp_state"}}
	for k, val := range fields {
		v.Set(k, val)
	}
	return c.post(v)
}

func (c *apiClient) result(fields map[string]string) (*apiResp, error) {
	v := url.Values{"action": {"frp_result"}}
	for k, val := range fields {
		v.Set(k, val)
	}
	return c.post(v)
}

func (c *apiClient) logs(token, cursor string, lines []logLine, next int64) (*apiResp, error) {
	if lines == nil {
		lines = []logLine{}
	}
	blob, err := json.Marshal(lines)
	if err != nil {
		return nil, err
	}
	v := url.Values{
		"action":      {"frp_logs"},
		"token":       {token},
		"cursor":      {cursor},
		"lines":       {string(blob)},
		"next_cursor": {itoa(int(next))},
	}
	return c.post(v)
}
