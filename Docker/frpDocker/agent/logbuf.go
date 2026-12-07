package main

import (
	"bytes"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"time"
)

type logLine struct {
	Seq   int64  `json:"-"`
	TS    int64  `json:"ts"`
	Level string `json:"level"`
	Msg   string `json:"msg"`
}

// ringBuf 只留最近 N 行。中心点"看日志"时才把这 N 行捎回去，平时不占流量。
type ringBuf struct {
	mu  sync.Mutex
	buf []logLine
	seq int64
	max int
}

func newRing(n int) *ringBuf { return &ringBuf{max: n} }

func (r *ringBuf) add(l logLine) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.seq++
	l.Seq = r.seq
	r.buf = append(r.buf, l)
	if len(r.buf) > r.max {
		r.buf = r.buf[len(r.buf)-r.max:]
	}
}

// since 返回 cursor 之后的行，最多 limit 条，并给新的 cursor
func (r *ringBuf) since(cursor int64, limit int) ([]logLine, int64) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if limit <= 0 || limit > r.max {
		limit = r.max
	}
	out := make([]logLine, 0, limit)
	for _, l := range r.buf {
		if l.Seq > cursor {
			out = append(out, l)
		}
	}
	if len(out) > limit {
		out = out[len(out)-limit:]
	}
	if len(out) == 0 {
		return out, cursor
	}
	return out, out[len(out)-1].Seq
}

// startLogTail 跟随 /data/logs/frpc.log：既镜像到 stdout（docker logs 能看到），
// 又灌进 ringBuf（中心取日志用）。文件被截断/轮转时重新打开。
func (a *agent) startLogTail() {
	go func() {
		path := filepath.Join(a.o.dataDir, "logs", "frpc.log")
		var f *os.File
		var off int64
		var carry []byte
		chunk := make([]byte, 8192)

		reopen := func() {
			if f != nil {
				f.Close()
				f = nil
			}
			var err error
			f, err = os.Open(path)
			if err != nil {
				f = nil
				return
			}
			if off, err = f.Seek(0, 1); err != nil {
				off = 0
			}
			carry = carry[:0]
		}
		reopen()

		for {
			if f == nil {
				time.Sleep(500 * time.Millisecond)
				reopen()
				continue
			}
			// 文件被轮转或截断：大小回退就重开
			if fi, err := os.Stat(path); err != nil || fi.Size() < off {
				reopen()
				continue
			}
			n, err := f.Read(chunk)
			if n > 0 {
				off += int64(n)
				carry = append(carry, chunk[:n]...)
				for {
					i := bytes.IndexByte(carry, '\n')
					if i < 0 {
						break
					}
					a.emitLog(string(carry[:i]))
					carry = carry[i+1:]
				}
				if len(carry) > 8192 { // 单行过长，别把内存撑爆
					a.emitLog(string(carry))
					carry = carry[:0]
				}
				continue
			}
			if err != nil {
				time.Sleep(300 * time.Millisecond)
			}
		}
	}()
}

func (a *agent) emitLog(line string) {
	line = strings.TrimRight(line, "\r\n")
	if line == "" {
		return
	}
	level := "info"
	switch {
	case strings.Contains(line, "[E]"):
		level = "error"
	case strings.Contains(line, "[W]"):
		level = "warn"
	case strings.Contains(line, "[D]"):
		level = "debug"
	}
	if len(line) > 500 {
		line = line[:500]
	}
	a.logs.add(logLine{TS: time.Now().Unix(), Level: level, Msg: line})
	fmt.Println("frpc |", line)
}
