// Copyright (C) 2023 Percona LLC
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

// Package burst runs the second, loopback-only vmagent that scrapes bursts and carries atc_* metrics (spec 7.6).
package burst

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"golang.org/x/sys/unix"

	"github.com/percona/pmm/agent/agents/atc/scrape"
	"github.com/percona/pmm/utils/pdeathsig"
)

const (
	gomaxprocs     = 2
	startTimeout   = 10 * time.Second
	requestTimeout = 3 * time.Second
	stopTimeout    = 5 * time.Second
	emptyConfig    = "scrape_configs: []\n"
)

// Ports reserves and releases ports in the supervisor's registry.
type Ports interface {
	ReservePort() (uint16, error)
	ReleasePort(port uint16) error
}

// Params configure the burst vmagent.
type Params struct {
	Binary         string
	Dir            string
	RemoteWriteURL string
	Username       string
	Password       string
	InsecureTLS    bool
	Ports          Ports
}

// ScrapeState is one target's last scrape.
type ScrapeState struct {
	Job      string
	Duration float64
	Error    string
}

// Vmagent is a running burst vmagent.
type Vmagent struct {
	p      Params
	port   uint16
	cmd    *exec.Cmd
	done   chan struct{}
	client *http.Client

	stopOnce sync.Once
	stopErr  error
}

func args(p Params, port uint16) []string {
	a := []string{
		"-envflag.enable",
		"-promscrape.config=" + filepath.Join(p.Dir, "config.yml"),
		"-remoteWrite.url=" + p.RemoteWriteURL,
		"-remoteWrite.tmpDataPath=" + filepath.Join(p.Dir, "queue"),
		"-remoteWrite.disableOnDiskQueue",
		"-remoteWrite.dropSamplesOnOverload",
		"-remoteWrite.relabelConfig=" + filepath.Join(p.Dir, "relabel.yml"),
	}
	if p.InsecureTLS {
		a = append(a, "-remoteWrite.tlsInsecureSkipVerify")
	}
	return append(a,
		"-httpListenAddr="+net.JoinHostPort("127.0.0.1", strconv.Itoa(int(port))),
		"-memory.allowedBytes=64MiB",
		"-loggerLevel=ERROR",
	)
}

// quote makes a value vmagent reads whole; it splits unquoted flag values on commas.
func quote(s string) string {
	var b bytes.Buffer
	enc := json.NewEncoder(&b)
	enc.SetEscapeHTML(false)
	_ = enc.Encode(s)
	return strings.TrimSuffix(b.String(), "\n")
}

func env(p Params) []string {
	return []string{
		"GOMAXPROCS=" + strconv.Itoa(gomaxprocs),
		"remoteWrite_basicAuth_username=" + quote(p.Username),
		"remoteWrite_basicAuth_password=" + quote(p.Password),
	}
}

func prepare(dir string) error {
	err := os.MkdirAll(dir, 0o700)
	if err != nil {
		return fmt.Errorf("cannot create %s: %w", dir, err)
	}
	err = os.RemoveAll(filepath.Join(dir, "queue"))
	if err != nil {
		return fmt.Errorf("cannot remove the old queue: %w", err)
	}
	err = writeFile(filepath.Join(dir, "config.yml"), emptyConfig)
	if err != nil {
		return err
	}
	return writeFile(filepath.Join(dir, "relabel.yml"), scrape.RelabelConfig)
}

func writeFile(path, text string) error {
	tmp := path + ".tmp"
	err := os.WriteFile(tmp, []byte(text), 0o600)
	if err != nil {
		return fmt.Errorf("cannot write %s: %w", path, err)
	}
	err = os.Rename(tmp, path)
	if err != nil {
		return fmt.Errorf("cannot write %s: %w", path, err)
	}
	return nil
}

func portFree(port uint16) error {
	l, err := net.Listen("tcp", net.JoinHostPort("127.0.0.1", strconv.Itoa(int(port))))
	if err != nil {
		return fmt.Errorf("port %d is not free: %w", port, err)
	}
	return l.Close()
}

// Start removes leftovers of an earlier run, then starts vmagent with an empty scrape config and waits until it is healthy.
func Start(ctx context.Context, p Params) (*Vmagent, error) {
	err := prepare(p.Dir)
	if err != nil {
		return nil, err
	}
	port, err := p.Ports.ReservePort()
	if err != nil {
		return nil, fmt.Errorf("cannot reserve a port: %w", err)
	}
	v, err := launch(ctx, p, port)
	if err != nil {
		_ = p.Ports.ReleasePort(port)
		return nil, err
	}
	return v, nil
}

func launch(ctx context.Context, p Params, port uint16) (*Vmagent, error) {
	err := portFree(port)
	if err != nil {
		return nil, err
	}
	logFile, err := os.OpenFile(filepath.Join(p.Dir, "vmagent.log"), os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		return nil, fmt.Errorf("cannot open the vmagent log: %w", err)
	}
	defer logFile.Close()                           //nolint:errcheck
	cmd := exec.Command(p.Binary, args(p, port)...) //nolint:gosec
	cmd.Env = env(p)
	cmd.Dir = "/"
	cmd.Stdout, cmd.Stderr = logFile, logFile
	pdeathsig.Set(cmd, unix.SIGKILL)
	err = cmd.Start()
	if err != nil {
		return nil, fmt.Errorf("cannot start vmagent: %w", err)
	}
	v := &Vmagent{p: p, port: port, cmd: cmd, done: make(chan struct{}), client: &http.Client{Timeout: requestTimeout}}
	go func() {
		_ = cmd.Wait()
		close(v.done)
	}()
	err = v.waitReady(ctx)
	if err != nil {
		v.kill()
		return nil, err
	}
	return v, nil
}

func (v *Vmagent) waitReady(ctx context.Context) error {
	deadline := time.Now().Add(startTimeout)
	for time.Now().Before(deadline) {
		select {
		case <-v.done:
			return fmt.Errorf("vmagent exited at start, see %s", filepath.Join(v.p.Dir, "vmagent.log"))
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(50 * time.Millisecond):
		}
		body, err := v.request(ctx, http.MethodGet, "/health")
		if err == nil && strings.TrimSpace(string(body)) == "OK" {
			return nil
		}
	}
	return errors.New("vmagent did not become ready")
}

// Address is vmagent's loopback HTTP address.
func (v *Vmagent) Address() string {
	return net.JoinHostPort("127.0.0.1", strconv.Itoa(int(v.port)))
}

func (v *Vmagent) request(ctx context.Context, method, path string) ([]byte, error) {
	ctx, cancel := context.WithTimeout(ctx, requestTimeout)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, method, "http://"+v.Address()+path, nil)
	if err != nil {
		return nil, err
	}
	resp, err := v.client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close() //nolint:errcheck
	body, err := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	if err != nil {
		return nil, err
	}
	if resp.StatusCode != http.StatusOK && resp.StatusCode != http.StatusNoContent {
		return nil, fmt.Errorf("vmagent %s %s: %s", method, path, resp.Status)
	}
	return body, nil
}

// Apply writes the scrape config and reloads vmagent.
func (v *Vmagent) Apply(cfg string) error {
	err := writeFile(filepath.Join(v.p.Dir, "config.yml"), cfg)
	if err != nil {
		return err
	}
	_, err = v.request(context.Background(), http.MethodPost, "/-/reload")
	if err != nil {
		return fmt.Errorf("cannot reload vmagent: %w", err)
	}
	return nil
}

// Scrapes returns the last scrape of every active target.
func (v *Vmagent) Scrapes() ([]ScrapeState, error) {
	body, err := v.request(context.Background(), http.MethodGet, "/api/v1/targets")
	if err != nil {
		return nil, err
	}
	var resp struct {
		Data struct {
			ActiveTargets []struct {
				ScrapePool         string            `json:"scrapePool"`
				Labels             map[string]string `json:"labels"`
				LastScrapeDuration float64           `json:"lastScrapeDuration"`
				LastError          string            `json:"lastError"`
			} `json:"activeTargets"`
		} `json:"data"`
	}
	err = json.Unmarshal(body, &resp)
	if err != nil {
		return nil, fmt.Errorf("cannot read vmagent targets: %w", err)
	}
	out := make([]ScrapeState, 0, len(resp.Data.ActiveTargets))
	for _, t := range resp.Data.ActiveTargets {
		job := t.ScrapePool
		if job == "" {
			job = t.Labels["job"]
		}
		out = append(out, ScrapeState{Job: job, Duration: t.LastScrapeDuration, Error: t.LastError})
	}
	return out, nil
}

// RSS is vmagent's resident memory in bytes.
func (v *Vmagent) RSS() (int64, error) {
	f, err := os.Open(fmt.Sprintf("/proc/%d/status", v.cmd.Process.Pid))
	if err != nil {
		return 0, fmt.Errorf("cannot read vmagent memory: %w", err)
	}
	defer f.Close() //nolint:errcheck
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		fields := strings.Fields(sc.Text())
		if len(fields) >= 2 && fields[0] == "VmRSS:" {
			kb, err := strconv.ParseInt(fields[1], 10, 64)
			if err != nil {
				return 0, fmt.Errorf("cannot read vmagent memory: %w", err)
			}
			return kb << 10, nil
		}
	}
	return 0, errors.New("vmagent memory is not reported")
}

// Running reports whether the process is alive.
func (v *Vmagent) Running() bool {
	select {
	case <-v.done:
		return false
	default:
		return true
	}
}

// Stop sends SIGTERM, then SIGKILL after 5 s, and releases the port; calling it again does nothing.
func (v *Vmagent) Stop() error {
	v.stopOnce.Do(func() {
		_ = v.cmd.Process.Signal(syscall.SIGTERM)
		select {
		case <-v.done:
		case <-time.After(stopTimeout):
			v.kill()
		}
		v.stopErr = v.p.Ports.ReleasePort(v.port)
	})
	return v.stopErr
}

func (v *Vmagent) kill() {
	_ = v.cmd.Process.Kill()
	<-v.done
}
