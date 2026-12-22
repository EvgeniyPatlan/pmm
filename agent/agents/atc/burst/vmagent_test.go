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

package burst

import (
	"bufio"
	"encoding/json"
	"fmt"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/stretchr/testify/assert"
	"github.com/stretchr/testify/require"
)

var fakeVM string

func TestMain(m *testing.M) {
	if os.Getenv("ATC_HELPER_DIR") != "" {
		os.Exit(m.Run())
	}
	dir, err := os.MkdirTemp("", "fakevm")
	if err != nil {
		panic(err)
	}
	fakeVM = filepath.Join(dir, "fakevm")
	out, err := exec.Command("go", "build", "-o", fakeVM, "./testdata/fakevm").CombinedOutput()
	if err != nil {
		panic(string(out))
	}
	code := m.Run()
	_ = os.RemoveAll(dir)
	os.Exit(code)
}

type ports struct {
	reserved []uint16
	released []uint16
}

func (p *ports) ReservePort() (uint16, error) {
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return 0, err
	}
	port := uint16(l.Addr().(*net.TCPAddr).Port)
	_ = l.Close()
	p.reserved = append(p.reserved, port)
	return port, nil
}

func (p *ports) ReleasePort(port uint16) error {
	p.released = append(p.released, port)
	return nil
}

func params(t *testing.T, binary string) (Params, *ports) {
	t.Helper()
	p := &ports{}
	return Params{
		Binary: binary, Dir: filepath.Join(t.TempDir(), "burst"), RemoteWriteURL: "https://127.0.0.1:1/victoriametrics/api/v1/write",
		Username: "admin", Password: "pa,ss\"word", Ports: p,
	}, p
}

func readJSON(t *testing.T, path string, v any) {
	t.Helper()
	b, err := os.ReadFile(path)
	require.NoError(t, err)
	require.NoError(t, json.Unmarshal(b, v))
}

func TestArgs(t *testing.T) {
	p, _ := params(t, "vmagent")
	want := []string{
		"-envflag.enable",
		"-promscrape.config=" + filepath.Join(p.Dir, "config.yml"),
		"-remoteWrite.url=https://127.0.0.1:1/victoriametrics/api/v1/write",
		"-remoteWrite.tmpDataPath=" + filepath.Join(p.Dir, "queue"),
		"-remoteWrite.disableOnDiskQueue",
		"-remoteWrite.dropSamplesOnOverload",
		"-remoteWrite.relabelConfig=" + filepath.Join(p.Dir, "relabel.yml"),
		"-httpListenAddr=127.0.0.1:42001",
		"-memory.allowedBytes=64MiB",
		"-loggerLevel=ERROR",
	}
	assert.Equal(t, want, args(p, 42001))
	p.InsecureTLS = true
	got := args(p, 42001)
	assert.Equal(t, "-remoteWrite.tlsInsecureSkipVerify", got[7])
	assert.Len(t, got, len(want)+1)
	assert.Equal(t, []string{
		"GOMAXPROCS=2",
		`remoteWrite_basicAuth_username="admin"`,
		`remoteWrite_basicAuth_password="pa,ss\"word"`,
	}, env(p))
}

func TestStartRunsWithOnlyItsOwnEnv(t *testing.T) {
	t.Setenv("VMAGENT_remoteWrite_url", "http://stranger")
	p, pp := params(t, fakeVM)
	v, err := Start(t.Context(), p)
	require.NoError(t, err)
	var gotEnv, gotArgs []string
	readJSON(t, filepath.Join(p.Dir, "fake-env"), &gotEnv)
	readJSON(t, filepath.Join(p.Dir, "fake-args"), &gotArgs)
	assert.ElementsMatch(t, env(p), gotEnv)
	assert.Equal(t, args(p, pp.reserved[0]), gotArgs)
	require.NoError(t, v.Stop())
	assert.Equal(t, pp.reserved, pp.released)
	require.NoError(t, v.Stop())
	assert.Len(t, pp.released, 1)
}

func TestLeftoverConfigRemoved(t *testing.T) {
	p, _ := params(t, fakeVM)
	require.NoError(t, os.MkdirAll(filepath.Join(p.Dir, "queue"), 0o700))
	require.NoError(t, os.WriteFile(filepath.Join(p.Dir, "config.yml"), []byte("scrape_configs:\n- job_name: atc_burst\n"), 0o600))
	require.NoError(t, os.WriteFile(filepath.Join(p.Dir, "queue", "x"), []byte("x"), 0o600))
	v, err := Start(t.Context(), p)
	require.NoError(t, err)
	t.Cleanup(func() { _ = v.Stop() })
	b, err := os.ReadFile(filepath.Join(p.Dir, "config.yml"))
	require.NoError(t, err)
	assert.NotContains(t, string(b), "atc_burst")
	assert.NoFileExists(t, filepath.Join(p.Dir, "queue", "x"))
}

func TestApplyReloads(t *testing.T) {
	p, _ := params(t, fakeVM)
	v, err := Start(t.Context(), p)
	require.NoError(t, err)
	t.Cleanup(func() { _ = v.Stop() })
	for i := 1; i <= 2; i++ {
		require.NoError(t, v.Apply(fmt.Sprintf("scrape_configs: [] # %d\n", i)))
		var n int
		readJSON(t, filepath.Join(p.Dir, "fake-reloads"), &n)
		assert.Equal(t, i, n)
	}
	fi, err := os.Stat(filepath.Join(p.Dir, "config.yml"))
	require.NoError(t, err)
	assert.Equal(t, os.FileMode(0o600), fi.Mode().Perm())
	b, err := os.ReadFile(filepath.Join(p.Dir, "config.yml"))
	require.NoError(t, err)
	assert.Equal(t, "scrape_configs: [] # 2\n", string(b))
}

func TestScrapes(t *testing.T) {
	p, _ := params(t, fakeVM)
	v, err := Start(t.Context(), p)
	require.NoError(t, err)
	t.Cleanup(func() { _ = v.Stop() })
	body := `{"status":"success","data":{"activeTargets":[` +
		`{"scrapePool":"atc_burst","labels":{"job":"atc_burst"},"lastScrapeDuration":1.25,"lastError":"timeout","health":"down"},` +
		`{"scrapePool":"atc_agent","labels":{"job":"atc_agent"},"lastScrapeDuration":0.01,"lastError":"","health":"up"}]}}`
	require.NoError(t, os.WriteFile(filepath.Join(p.Dir, "fake-targets.json"), []byte(body), 0o600))
	got, err := v.Scrapes()
	require.NoError(t, err)
	assert.Equal(t, []ScrapeState{{Job: "atc_burst", Duration: 1.25, Error: "timeout"}, {Job: "atc_agent", Duration: 0.01}}, got)
}

func TestRSSOverLimitReported(t *testing.T) {
	p, _ := params(t, fakeVM)
	require.NoError(t, os.MkdirAll(p.Dir, 0o700))
	require.NoError(t, os.WriteFile(filepath.Join(p.Dir, "fake-rss-mib"), []byte("70"), 0o600))
	v, err := Start(t.Context(), p)
	require.NoError(t, err)
	t.Cleanup(func() { _ = v.Stop() })
	rss, err := v.RSS()
	require.NoError(t, err)
	assert.Greater(t, rss, int64(64<<20))
}

func TestStartFailsWhenBinaryExits(t *testing.T) {
	p, pp := params(t, "/bin/false")
	_, err := Start(t.Context(), p)
	require.Error(t, err)
	assert.Equal(t, pp.reserved, pp.released)
}

func TestHelperParent(t *testing.T) {
	dir := os.Getenv("ATC_HELPER_DIR")
	if dir == "" {
		t.Skip("helper process only")
	}
	v, err := Start(t.Context(), Params{Binary: os.Getenv("ATC_HELPER_BIN"), Dir: dir, RemoteWriteURL: "http://127.0.0.1:1/", Ports: &ports{}})
	require.NoError(t, err)
	fmt.Println("pid", v.cmd.Process.Pid)
	time.Sleep(time.Minute)
}

func gone(pid int) bool {
	b, err := os.ReadFile(fmt.Sprintf("/proc/%d/stat", pid))
	if err != nil {
		return true
	}
	fields := strings.Fields(string(b))
	return len(fields) > 2 && fields[2] == "Z"
}

func TestDiesWithParent(t *testing.T) {
	helper := exec.Command(os.Args[0], "-test.run=^TestHelperParent$", "-test.v")
	helper.Env = append(os.Environ(), "ATC_HELPER_DIR="+filepath.Join(t.TempDir(), "burst"), "ATC_HELPER_BIN="+fakeVM)
	out, err := helper.StdoutPipe()
	require.NoError(t, err)
	require.NoError(t, helper.Start())
	sc := bufio.NewScanner(out)
	pid := 0
	for sc.Scan() {
		f := strings.Fields(sc.Text())
		if len(f) == 2 && f[0] == "pid" {
			pid, _ = strconv.Atoi(f[1])
			break
		}
	}
	require.Positive(t, pid)
	require.False(t, gone(pid))
	require.NoError(t, helper.Process.Signal(syscall.SIGKILL))
	_ = helper.Wait()
	assert.Eventually(t, func() bool { return gone(pid) }, time.Second, 20*time.Millisecond)
	if !gone(pid) {
		_ = syscall.Kill(pid, syscall.SIGKILL)
	}
}

func TestRealVmagent(t *testing.T) {
	bin := os.Getenv("ATC_TEST_VMAGENT")
	if testing.Short() || bin == "" {
		t.Skip("needs ATC_TEST_VMAGENT and no -short")
	}
	p, _ := params(t, bin)
	v, err := Start(t.Context(), p)
	require.NoError(t, err)
	self := fmt.Sprintf("scrape_configs:\n- job_name: atc_agent\n  scrape_interval: 5s\n  static_configs:\n  - targets: ['%s']\n", v.Address())
	require.NoError(t, v.Apply(self))
	require.NoError(t, v.Apply(self))
	peak := int64(0)
	for range 12 {
		time.Sleep(5 * time.Second)
		rss, err := v.RSS()
		require.NoError(t, err)
		peak = max(peak, rss)
	}
	assert.Less(t, peak, int64(64<<20))
	scrapes, err := v.Scrapes()
	require.NoError(t, err)
	assert.True(t, slices.ContainsFunc(scrapes, func(s ScrapeState) bool { return s.Job == "atc_agent" }))
	require.NoError(t, v.Stop())
	t.Logf("peak RSS %d MiB", peak>>20)
}
