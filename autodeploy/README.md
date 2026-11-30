# Exporter auto-deployment and Prometheus target sync

Automation that deploys the jobstats exporters (cgroup, node, nvidia-gpu)
to new Slurm nodes and keeps the Prometheus file_sd target files in sync
with the Slurm cluster. It is split into two independent services, one
per host, because the Prometheus server (`core025`) cannot run clush/salt
against the compute nodes:

| Host | Service | Does |
|------|---------|------|
| **admin001** | `exporter-deploy.timer` → `deploy_exporters.py` | Deploys exporters to new nodes via clush + salt |
| **admin001** | `exporter-verify.timer` → `deploy_exporters.py --verify` | Weekly: re-checks deployed nodes and redeploys exporters that went missing (e.g. a rebuilt node) |
| **core025** (Prometheus) | `prometheus-targets-sync.timer` → `sync_prometheus_targets.py` | Adds new nodes to / removes departed nodes from the target files |

The two services do not talk to each other. They are coupled only through
the exporters themselves: admin001 deploys an exporter, and core025 adds a
node to a targets file once that node's exporter answers on its port.

```
admin001                                       core025 (Prometheus)
  scontrol: list Slurm nodes                     scontrol: list Slurm nodes
  probe exporter ports                           probe exporter ports
  clush + salt-call: deploy  ──► compute ◄──     add/remove entries in
  state: /var/lib/exporter-deploy/  nodes        /db/prometheus/targets/*.yml
                                                 state: /var/lib/prometheus-targets-sync/
```

Files:

- `exporter_common.py` — shared code (exporter list, Slurm query, port probe); install on both hosts
- `deploy_exporters.py`, `exporter-deploy.service`, `exporter-deploy.timer` — admin001
- `exporter-verify.service`, `exporter-verify.timer` — admin001, weekly `deploy_exporters.py --verify`
- `sync_prometheus_targets.py`, `prometheus-targets-sync.service`, `prometheus-targets-sync.timer` — core025

Exporters, ports, and salt states (defined in `exporter_common.py`):

| Exporter | Targets file | Port | Salt state | Nodes |
|----------|--------------|------|------------|-------|
| cgroup | `cgroup_targets.yml` | 9306 | `engaging.role.cgroup-exporter` | all |
| gpu | `gpu_targets.yml` | 9445 | `engaging.role.nvidia-gpu-exporter` | GPU nodes (gpu GRES) |
| node | `node_targets.yml` | 9100 | `engaging.role.node-exporter` | all |

Nodes are listed with `scontrol -o show node`, which includes every node
defined in Slurm, even nodes in no partition. A node counts as a GPU node
if its `Gres` contains a `gpu` entry. Scrape addresses are
`<node>.inband:<port>`.

## admin001: `deploy_exporters.py`

Each run (4x daily by default):

1. Lists all Slurm nodes and leaves out those with the Slurm node feature
   `centos7` (`sinfo -o "%N %f"`; `EXCLUDED_FEATURES`, or `--exclude-feature`,
   repeatable to exclude several, e.g.
   `--exclude-feature centos7 --exclude-feature sles15`). They are skipped
   without being contacted.

   Ubuntu nodes (feature `ubuntu22`, `ubuntu24`, or any other feature
   matching `ubuntu*`; `NO_DEPLOY_FEATURES`, or `--no-deploy-feature`,
   repeatable) are skipped the same way: their exporters are installed by
   a different process, so this script never deploys to them, verifies
   them, or contacts them. This applies to admin001 only — on core025
   they are regular nodes and are added to the targets files once their
   exporters answer.

   Every other node is eligible, including nodes with no features at all.
   Feature names may be shell-style patterns; the match ignores case.
2. Drops nodes that are no longer in Slurm from the deployment state, so
   a node re-added later under the same name gets deployed again.
3. For each exporter, takes nodes not yet marked deployed and probes the
   exporter port (`http://<node>.inband:<port>/metrics`). Nodes where it
   already answers are marked deployed without running salt. This also
   bootstraps the state on the first run.
4. Runs a readiness check on the remaining nodes:
   - **Slurm state** healthy — down, drained, failing, maintenance,
     powered off, rebooting, or not-responding nodes are retried next run;
   - **ssh** reachable via clush;
   - **OS** RHEL/Rocky >= 8 (`ALLOWED_OS_IDS` / `MIN_OS_MAJOR`) — a second
     check on the node itself, e.g. for a CentOS 7 node that is not tagged
     `centos7` in Slurm. Nodes
     failing either check are never deployed, so their exporters never
     answer and core025 never adds them as targets;
   - **load** — 1-min load <= `CPUs * --max-load-ratio` (default 1.0).
5. Deploys to ready nodes:

   ```
   clush -o "-oConnectTimeout=3" -w <nodes> 'salt-call state.apply engaging.role.cgroup-exporter'
   clush -o "-oConnectTimeout=3" -w <nodes> 'salt-call state.apply engaging.role.node-exporter'
   clush -o "-oConnectTimeout=3" -w <gpu_nodes> 'salt-call state.apply engaging.role.nvidia-gpu-exporter'
   ```

   Success is recorded per exporter in `/var/lib/exporter-deploy/state.json`.
   Failed nodes stay pending and are retried next run (salt states are
   idempotent).

### Weekly verification: `deploy_exporters.py --verify`

The steps above only look at nodes not yet recorded as deployed. A node
that is rebuilt under the same name keeps its entry in the state file and
in the targets files, so nothing would redeploy its exporters.
`exporter-verify.timer` (Sunday 05:00) therefore runs the same script with
`--verify`, which adds one step before step 3: it probes the exporter
port of every node recorded as deployed and acts on the result:

| Probe result | Meaning | Action |
|--------------|---------|--------|
| HTTP 200 | exporter is running | none |
| connection refused | node is up, nothing listens on the port: exporter is gone | redeploy |
| no route to host, name not resolved, timeout | node is down, unreachable or hung | skip |
| answers, but not HTTP 200 | exporter is running but broken | warning in the log, no redeploy |

A port that refuses the connection is probed a second time after 15
seconds, so an exporter that was only restarting is left alone. Nodes to
redeploy are dropped from the state and go through steps 4 and 5 in the
same run, i.e. the same Slurm state / ssh / OS / load checks as a new
node; a node that is not ready stays pending and is picked up by the
regular 4x-daily run. Skipped nodes stay recorded as deployed and are
checked again the next week.

If more than `--max-redeploy` nodes (default 20) lost an exporter in one
run, none of them is redeployed and the run fails: that many at once
points to a network or firewall problem on admin001 rather than rebuilt
nodes. Check the list in the log, then run
`deploy_exporters.py --verify --force` if it is real. New nodes are still
deployed in that case.

The targets files on core025 need no change: the node's entries are still
there, and Prometheus scrapes it again as soon as the exporters are back.

The weekly and the regular runs share the state file. The script holds a
lock (`/var/lib/exporter-deploy/state.json.lock`) while it runs, so a run
that starts while another is going waits for it to finish.

Requirements on admin001: python3 (stdlib only), `scontrol`, `clush` with
passwordless ssh to compute nodes, `salt-call` on compute nodes, and HTTP
access to the exporter ports. If HTTP to the nodes is blocked, use
`--no-probe`; the state file is then the only record of deployed nodes,
and `--verify` cannot be used. The ports are always probed directly, never
through an `http_proxy` set in the environment.

## core025: `sync_prometheus_targets.py`

Each run (hourly by default) edits the files in `/db/prometheus/targets`
locally:

1. Lists all Slurm nodes. Nodes with the feature `centos7` (same rule and
   `--exclude-feature` option as on admin001) are not eligible to be
   targets; every other node is. That includes Ubuntu nodes (`ubuntu22`,
   `ubuntu24`): admin001 does not deploy to them, but they are handled
   here like any other node, on the same ports.
2. **Add**: for each eligible node missing from a targets file (GPU nodes only
   for `gpu_targets.yml`), probes the exporter port and appends
   `'<node>.inband:<port>'` only if the exporter answers. New nodes appear
   within about an hour of admin001 deploying them.
3. **Remove**: drops entries for nodes that are no longer defined in Slurm,
   or that are still in Slurm but have an excluded feature (e.g. existing
   `centos7` entries). Safety rails:
   - Only **managed** entries are removed: nodes this script has seen in
     Slurm at least once, or whose name matches `--node-pattern` (default
     `^node\d`, which catches nodes decommissioned before the sync was first
     installed). Other targets (e.g. infrastructure servers such as
     `infra01` in `node_targets.yml`) are never touched; each run logs them
     as "leaving N entries untouched".
   - A node must be ineligible in `--remove-after` consecutive runs
     (default 2) before removal, so one bad Slurm query cannot drop it.
   - If more than `--max-remove` nodes (default 20) would be removed in one
     run, nothing is removed and the run fails. Use `--force` to confirm a
     large decommission — including the first cleanup of existing centos7
     entries if there are more than 20:
     `sync_prometheus_targets.py --dry-run` (check the list), then
     `sync_prometheus_targets.py --force` twice (the 2-run grace period).
   - An empty or failed Slurm query aborts the run.

   Nodes that are down or drained but still defined in Slurm are kept.

Edits preserve the rest of each file (labels, other target groups,
indentation, mode, ownership). Writes are atomic (temp file + rename), so
Prometheus file_sd sees the change without a reload.

Requirements on core025: python3 (stdlib only), write access to
`/db/prometheus/targets`, and either a working `scontrol` (Slurm client +
munge) or `--slurm-ssh USER@HOST` with a passwordless ssh key to a host
that has one (e.g. a login node).

## Installation

### With `deploy.sh` (recommended)

Run as root on **admin001** from a checkout of this repo. It installs the
deploy service locally and the target sync on core025 over ssh
(passwordless `root@core025` key required). Each side runs a `--dry-run`
check before its timer is enabled:

```bash
./autodeploy/deploy.sh                                   # admin001 + root@core025
./autodeploy/deploy.sh --slurm-ssh root@<login-node>     # core025 has no Slurm client
./autodeploy/deploy.sh --remote-only                     # redeploy only core025
./autodeploy/deploy.sh --no-enable                       # install, don't start timers
./autodeploy/deploy.sh --help
```

On admin001 it also disables the old `exporter-autodeploy.timer`, removes
its files, and carries its state over to `/var/lib/exporter-deploy/`
(skip with `--no-migrate`). On core025 it checks that the targets
directory is writable and that `scontrol` works (locally, or via
`--slurm-ssh`, which is saved as a systemd drop-in). Re-running the
script is safe; use it to roll out updated scripts too.

### Manual

On **both** hosts, copy the scripts to `/opt/exporter-autodeploy`
(`exporter_common.py` must sit next to the script that imports it):

```bash
mkdir -p /opt/exporter-autodeploy
cp exporter_common.py deploy_exporters.py sync_prometheus_targets.py /opt/exporter-autodeploy/
chmod +x /opt/exporter-autodeploy/deploy_exporters.py /opt/exporter-autodeploy/sync_prometheus_targets.py
```

**admin001:**

```bash
cp exporter-deploy.service exporter-deploy.timer \
   exporter-verify.service exporter-verify.timer /etc/systemd/system/
systemctl daemon-reload
/opt/exporter-autodeploy/deploy_exporters.py --dry-run
systemctl enable --now exporter-deploy.timer exporter-verify.timer
```

**core025:**

```bash
cp prometheus-targets-sync.service prometheus-targets-sync.timer /etc/systemd/system/
systemctl daemon-reload
/opt/exporter-autodeploy/sync_prometheus_targets.py --dry-run
systemctl enable --now prometheus-targets-sync.timer
```

If core025 has no Slurm client, add the ssh option to the unit:

```bash
systemctl edit prometheus-targets-sync.service
# [Service]
# ExecStart=
# ExecStart=/opt/exporter-autodeploy/sync_prometheus_targets.py --slurm-ssh root@<login-node>
```

### Migrating from the old combined `autodeploy_exporters.py`

The old single service ran on admin001 and edited the targets files on
vcore001 over ssh. To switch:

1. On admin001: `systemctl disable --now exporter-autodeploy.timer`, then
   remove `exporter-autodeploy.{service,timer}` and
   `/usr/local/bin/autodeploy_exporters.py`.
2. Optionally keep deployment history:
   `cp /var/lib/exporter-autodeploy/state.json /var/lib/exporter-deploy/state.json`
   (same format). Without it, the first run rebuilds the state by probing
   exporter ports.
3. Copy the current targets files from vcore001 to
   `/db/prometheus/targets` on core025 before enabling the sync timer. The
   first sync run marks every listed Slurm node as managed.

## Usage

```bash
# admin001
deploy_exporters.py --dry-run                # show what would be deployed
deploy_exporters.py --exclude '^testnode'    # skip nodes by regex
deploy_exporters.py --exclude-feature centos7 --exclude-feature sles15   # excluded features
deploy_exporters.py --no-deploy-feature 'ubuntu*' --no-deploy-feature debian12   # deployed by another process
deploy_exporters.py --max-load-ratio 2.0     # allow busier nodes
systemctl start exporter-deploy.service; journalctl -u exporter-deploy.service
deploy_exporters.py --verify --dry-run       # re-check deployed nodes, show what would be redeployed
deploy_exporters.py --verify                 # ... and redeploy missing exporters now
deploy_exporters.py --verify --force         # ... even if more than --max-redeploy nodes are affected
systemctl start exporter-verify.service; journalctl -u exporter-verify.service

# core025
sync_prometheus_targets.py --dry-run         # show adds/removes, change nothing
sync_prometheus_targets.py --no-remove       # add only
sync_prometheus_targets.py --force           # allow > --max-remove removals (decommission)
sync_prometheus_targets.py --remove-after 1  # remove as soon as a node leaves Slurm
systemctl start prometheus-targets-sync.service; journalctl -u prometheus-targets-sync.service
```

(Scripts live in `/opt/exporter-autodeploy/`.)

## Notes

- A rebuilt node gets its exporters back at the next weekly verification.
  To fix it sooner, run `deploy_exporters.py --verify` on admin001.
- To force a re-deploy on a node whose exporter still answers (e.g. after
  changing a salt state), apply salt directly with clush. The automation
  only deploys where the exporter port does not answer: it handles
  first-time deployment and exporters that went missing, not upgrades.
- The verification redeploys only when the port refuses the connection.
  A node whose firewall drops or rejects the exporter port looks like a
  node that is down and is skipped.
- A node that loses its GPU GRES but stays in Slurm is not removed from
  `gpu_targets.yml`; only nodes that leave Slurm entirely are removed.
- Do not put `ubuntu*` in `--exclude-feature` / `EXCLUDED_FEATURES`: that
  list is shared with core025, where it would remove the Ubuntu nodes from
  the targets files. Use `--no-deploy-feature` / `NO_DEPLOY_FEATURES`,
  which only affects admin001.
- `--exclude` on core025 means: never add matching nodes, and never
  remove their existing entries.
- GPU detection relies on `Gres=gpu:...` in slurm.conf. A new GPU node
  added before its GRES is configured is treated as CPU-only until a later
  run.
