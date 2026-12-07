package main

import (
	"encoding/json"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// 后台在 frps_state 的响应里下发的配置（规格 2.2）
type reloadCfg struct {
	Token      string `json:"token"`
	AllowPorts string `json:"allow_ports"`
	TLS        int    `json:"tls"`
}

type apiResp struct {
	Success int        `json:"success"`
	Msg     string     `json:"msg"`
	Code    int        `json:"code"`
	Rev     int        `json:"rev"`
	Config  *reloadCfg `json:"config"`
	Actions []string   `json:"actions"`
	Revoked int        `json:"revoked"`
}

type apiClient struct {
	url string
	key string
	hc  *http.Client
}

func newAPIClient(u, k string) *apiClient {
	return &apiClient{url: u, key: k, hc: &http.Client{Timeout: 20 * time.Second}}
}

func (c *apiClient) post(fields map[string]string) (*apiResp, error) {
	v := url.Values{}
	for k, val := range fields {
		v.Set(k, val)
	}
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
