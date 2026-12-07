package main

import (
	"bytes"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"
)

// startLogTail 跟随 /data/logs/frps.log 并镜像到 stdout。
// frps 0.69 只能择一输出（没有 toConsole 字段），落文件之后再镜像一次，
// docker logs 才照常可用。中心不取 frps 的日志，所以这里不需要缓冲。
func (a *agent) startLogTail() {
	go func() {
		path := filepath.Join(a.o.dataDir, "logs", "frps.log")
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
					line := strings.TrimRight(string(carry[:i]), "\r")
					if line != "" {
						fmt.Println("frps |", line)
					}
					carry = carry[i+1:]
				}
				if len(carry) > 8192 {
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
