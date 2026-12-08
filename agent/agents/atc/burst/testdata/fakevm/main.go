// Copyright (C) 2026 Percona LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//  http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// Command fakevm stands in for vmagent in tests: it records its arguments, environment and reloads next to its config.
package main

import (
	"encoding/json"
	"flag"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
)

var hold []byte

func main() {
	fs := flag.NewFlagSet("fakevm", flag.ContinueOnError)
	addr := fs.String("httpListenAddr", "", "")
	cfg := fs.String("promscrape.config", "", "")
	fs.Bool("envflag.enable", false, "")
	for _, name := range []string{"remoteWrite.url", "remoteWrite.tmpDataPath", "remoteWrite.relabelConfig", "memory.allowedBytes", "loggerLevel"} {
		fs.String(name, "", "")
	}
	for _, name := range []string{"remoteWrite.disableOnDiskQueue", "remoteWrite.dropSamplesOnOverload", "remoteWrite.tlsInsecureSkipVerify"} {
		fs.Bool(name, false, "")
	}
	if fs.Parse(os.Args[1:]) != nil {
		os.Exit(2)
	}
	dir := filepath.Dir(*cfg)
	write(dir, "fake-args", os.Args[1:])
	write(dir, "fake-env", os.Environ())
	b, err := os.ReadFile(filepath.Join(dir, "fake-rss-mib"))
	if err == nil {
		mib, _ := strconv.Atoi(strings.TrimSpace(string(b)))
		hold = make([]byte, mib<<20)
		for i := range hold {
			hold[i] = 1
		}
	}
	var mu sync.Mutex
	reloads := 0
	mux := http.NewServeMux()
	mux.HandleFunc("/health", func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write([]byte("OK")) })
	mux.HandleFunc("/-/reload", func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		defer mu.Unlock()
		reloads++
		write(dir, "fake-reloads", reloads)
	})
	mux.HandleFunc("/api/v1/targets", func(w http.ResponseWriter, _ *http.Request) {
		b, err := os.ReadFile(filepath.Join(dir, "fake-targets.json"))
		if err != nil {
			b = []byte(`{"status":"success","data":{"activeTargets":[]}}`)
		}
		_, _ = w.Write(b)
	})
	sig := make(chan os.Signal, 1)
	signal.Notify(sig, syscall.SIGTERM)
	go func() {
		<-sig
		os.Exit(0)
	}()
	_ = http.ListenAndServe(*addr, mux) //nolint:gosec
}

func write(dir, name string, v any) {
	b, _ := json.Marshal(v)
	_ = os.WriteFile(filepath.Join(dir, name), b, 0o600)
}
