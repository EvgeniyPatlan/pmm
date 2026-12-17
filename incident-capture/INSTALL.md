# Install PMM Incident Capture on your own PMM

Incident Capture is part of pmm-agent. Installing it means replacing pmm-agent on a client host with this build,
turning capture on, and importing three dashboards. PMM Server is not changed. To go back, put the original pmm-agent
back.

This is a preview build. Install it on a test or staging host first.

## Requirements

- PMM Server 3.x with its own metrics storage (no external VictoriaMetrics). Tested with 3.11.0.
- pmm-client 3.11.0 on Linux x86_64, installed as a package or tarball, or run as the `percona/pmm-client:3.11.0`
  container.
- MySQL 8.0 or 8.4 (tested: Percona Server 8.4.13) with performance_schema on (the default), added to PMM on the same
  host with `pmm-admin add mysql`, through 127.0.0.1, localhost or a socket. Remote hosts and TLS client options are
  skipped, and pmm-agent logs why.
- No new MySQL grants. It reuses the account PMM's mysqld_exporter already uses, with one read-only connection.

## Get the build

Either download the prebuilt binary:

```bash
curl -fLO https://github.com/EvgeniyPatlan/pmm/releases/download/incident-capture-demo/pmm-incident-capture-3.11.0-linux-amd64.tar.gz
curl -fLO https://github.com/EvgeniyPatlan/pmm/releases/download/incident-capture-demo/pmm-incident-capture-3.11.0-linux-amd64.tar.gz.sha256
sha256sum -c pmm-incident-capture-3.11.0-linux-amd64.tar.gz.sha256
tar -xzf pmm-incident-capture-3.11.0-linux-amd64.tar.gz
cd pmm-incident-capture        # pmm-agent, dashboards/, INSTALL.md, COMMIT
```

or build it from source (needs only Docker):

```bash
git clone -b atc-stage2 https://github.com/EvgeniyPatlan/pmm.git
cd pmm/incident-capture && ./build.sh build    # -> bin/pmm-agent
```

## Install on a host (package or tarball pmm-client)

```bash
# 1. Replace pmm-agent, keeping the original
sudo systemctl stop pmm-agent
sudo cp /usr/local/percona/pmm/bin/pmm-agent /usr/local/percona/pmm/bin/pmm-agent.orig
sudo install -m 0755 pmm-agent /usr/local/percona/pmm/bin/pmm-agent

# 2. Turn capture on (shadow: rules start captures, the perceptron scores next to them)
sudo mkdir -p /etc/systemd/system/pmm-agent.service.d
printf '[Service]\nEnvironment=PMM_AGENT_ATC_MODE=shadow\n' | sudo tee /etc/systemd/system/pmm-agent.service.d/atc.conf
sudo systemctl daemon-reload
sudo systemctl start pmm-agent
```

Instead of the systemd drop-in you can add this to `/usr/local/percona/pmm/config/pmm-agent.yaml`:

```yaml
atc:
  mode: shadow
```

Modes: `off` (default), `record` (in-memory record only, no captures), `rules` (rules start captures), `shadow`
(rules start captures and the perceptron scores every second without acting).
`assist`: rules or the model start captures; needs an approved model, else runs shadow (rules if the weights are invalid).

## Install in a pmm-client container

```bash
cat > Dockerfile <<'EOF'
FROM percona/pmm-client:3.11.0
COPY --chown=1002:1002 pmm-agent /usr/local/percona/pmm/bin/pmm-agent
EOF
docker build -t pmm-client:incident-capture .
```

Run that image the way you run `percona/pmm-client:3.11.0` today, and add `-e PMM_AGENT_ATC_MODE=shadow`. The
container must share MySQL's network namespace or reach it on loopback, as the lab in `incident-capture/lab/lab.sh`
does.

## Import the dashboards

Run this on any machine with python3 and curl that can reach PMM Server:

```bash
GRAFANA_USER=admin GRAFANA_PASSWORD='<your PMM admin password>' GRAFANA_INSECURE=1 \
  ./dashboards/import.sh https://<pmm-server>/graph
```

`GRAFANA_INSECURE=1` accepts a self-signed certificate; leave it out if yours is trusted. A service account token
works too: `GRAFANA_TOKEN=<token>`. The dashboards go into a folder named Incident Capture: Service decision,
Incident detail, Cost and health. From a source checkout the script is at `agent/agents/atc/dashboards/import.sh`.

## Check it works

```bash
journalctl -u pmm-agent --since -10min | grep -i 'incident capture\|warm-up\|capture '
```

- You should see `Warm-up: only hard limits trigger until <time>` for each MySQL service. Normal captures start
  30 minutes after that, while it learns what normal looks like. Hard limits on disk and connections fire at once.
- A service it cannot watch is logged as `Incident capture skips the service: <reason>`.
- In PMM, Explore: `atc_mode` shows the mode for each service, and `atc_model_info` shows `round3-cba454d`.
- Captures are logged as `Capture <id> started: type ..., cause ...` and appear on Incident detail.

## Turn it off or remove it

- Pause at once without a restart: `sudo touch /usr/local/percona/pmm/data/atc/disable`, and remove the file to resume.
- Off: set the mode to `off` (or delete the drop-in) and restart pmm-agent.
- Remove: stop pmm-agent, move `pmm-agent.orig` back to `pmm-agent`, delete the drop-in, and start pmm-agent again.
  The dashboards can be deleted from the Incident Capture folder.

Nothing is written to MySQL, and PMM's own metrics, graphs and alerts are not changed, so removing it leaves nothing
behind except the data directory `/usr/local/percona/pmm/data/atc`.
