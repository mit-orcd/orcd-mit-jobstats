"""
Shared helpers for the jobstats exporter automation (ORCD MIT).

Used by:
  deploy_exporters.py         - admin node (admin001): deploys exporters
  sync_prometheus_targets.py  - Prometheus server (core025): keeps the
                                file_sd target files in sync with Slurm

Python 3.6+ stdlib only.
"""

import errno
import fnmatch
import json
import logging
import os
import re
import shlex
import socket
import subprocess
import tempfile
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

# exporter name -> (targets file, exporter port, salt state, gpu_only)
# gpu_only exporters are added/deployed only to nodes with gpu GRES in Slurm.
EXPORTERS = {
    "cgroup": ("cgroup_targets.yml", 9306, "engaging.role.cgroup-exporter", False),
    "gpu":    ("gpu_targets.yml",    9445, "engaging.role.nvidia-gpu-exporter", True),
    "node":   ("node_targets.yml",   9100, "engaging.role.node-exporter", False),
}

# Suffix appended to the Slurm node name to build the scrape address.
NODE_SUFFIX = ".inband"

# Nodes with any of these Slurm node features (`sinfo -o %f`) are left out:
# no exporters are deployed to them and they are removed from the Prometheus
# target files. Every other node is eligible, including nodes with no
# features at all. Both scripts accept --exclude-feature (repeatable) to
# override. Names may be shell-style patterns (e.g. "ubuntu*").
#
# Nodes that only need to be left out of the deployment from the admin
# node, but stay regular Prometheus targets (e.g. Ubuntu nodes, whose
# exporters are installed by a different process), do not belong here:
# see NO_DEPLOY_FEATURES in deploy_exporters.py.
EXCLUDED_FEATURES = ["centos7"]

# Slurm node states (scontrol State=, '+'-separated flags) that mean
# "don't touch this node now".
UNAVAILABLE_STATE_RE = re.compile(
    r"down|drain|fail|maint|not_responding|power|reboot|future|unknown|"
    r"invalid|cloud|resume", re.I)

LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"

log = logging.getLogger("exporter-automation")

# scontrol -o output is "Key=value Key=value ..."; some values (OS=,
# Reason=) contain spaces, so a value runs until the next " Key=".
_SCONTROL_KV_RE = re.compile(r"(\w+)=(.*?)(?=\s+\w+=|\s*$)")
_GPU_GRES_RE = re.compile(r"(^|,)gpu(:|\(|$)")


def run(cmd, input_text=None, timeout=None):
    """subprocess.run with captured text output (Python 3.6 compatible)."""
    return subprocess.run(cmd, input=input_text, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, universal_newlines=True,
                          timeout=timeout)


def quote_cmd(cmd):
    return " ".join(shlex.quote(c) for c in cmd)


def get_slurm_nodes(exclude_re=None, ssh_host=None):
    """Return (all_nodes, gpu_nodes, states, features) for every node
    defined in Slurm.

    Uses `scontrol -o show node`, which lists all configured nodes,
    including nodes not in any partition (sinfo would miss those).
    all_nodes/gpu_nodes are sorted lists; states maps node -> set of
    state flags (e.g. {'IDLE', 'DRAIN'}); features maps node -> set of
    available node features (same as `sinfo -o %f`, e.g. {'rocky8'}; empty
    if the node has none).
    If ssh_host is set, scontrol runs there over ssh (for hosts without
    a Slurm client).

    Raises RuntimeError if Slurm cannot be queried.
    """
    cmd = ["scontrol", "-o", "show", "node"]
    if ssh_host:
        cmd = ["ssh", "-oConnectTimeout=10", "-oBatchMode=yes", ssh_host,
               quote_cmd(cmd)]
    try:
        result = run(cmd, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError("cannot run %s: %s" % (quote_cmd(cmd), e))
    if result.returncode != 0:
        raise RuntimeError("%s failed: %s" % (
            quote_cmd(cmd), result.stderr.strip() or "exit %d" % result.returncode))

    nodes, gpu_nodes, states, features = set(), set(), {}, {}
    for line in result.stdout.splitlines():
        fields = dict(_SCONTROL_KV_RE.findall(line.strip()))
        name = fields.get("NodeName")
        if not name:
            continue
        nodes.add(name)
        states[name] = {s for s in fields.get("State", "").split("+") if s}
        features[name] = {f for f in fields.get("AvailableFeatures", "").split(",")
                          if f and f != "(null)"}
        if _GPU_GRES_RE.search(fields.get("Gres", "")):
            gpu_nodes.add(name)

    if exclude_re:
        pattern = re.compile(exclude_re)
        excluded = {n for n in nodes if pattern.search(n)}
        if excluded:
            log.info("excluding %d node(s) matching %r: %s",
                     len(excluded), exclude_re, ",".join(sorted(excluded)))
        nodes -= excluded
        gpu_nodes -= excluded
    return sorted(nodes), sorted(gpu_nodes), states, features


def excluded_features(cli_features, default=None):
    """Return the set of excluded features (lower case): the command line
    values (--exclude-feature) if any were given, else default
    (EXCLUDED_FEATURES if not given). Empty names are dropped, so
    --exclude-feature '' excludes nothing."""
    if default is None:
        default = EXCLUDED_FEATURES
    names = default if cli_features is None else cli_features
    return {f.lower() for f in names if f}


def split_by_features(nodes, node_features, excluded):
    """Return (eligible, excluded_nodes) lists, keeping node order. A node
    is excluded if any of its features matches any of the excluded ones,
    which may be shell-style patterns (e.g. 'ubuntu*'); the match ignores
    case. Nodes with no features are eligible."""
    excluded = {f.lower() for f in excluded}
    keep, skip = [], []
    for n in nodes:
        features = {f.lower() for f in node_features.get(n, set())}
        matched = any(fnmatch.fnmatchcase(f, pattern)
                      for f in features for pattern in excluded)
        (skip if matched else keep).append(n)
    return keep, skip


def slurm_state_ok(node_states):
    """True if none of the node's Slurm state flags indicate unavailability."""
    if not node_states:
        return False
    return not any(UNAVAILABLE_STATE_RE.search(s) or s.endswith("*")
                   for s in node_states)


def target_address(node, port):
    return "%s%s:%d" % (node, NODE_SUFFIX, port)


# Results of probing an exporter port (probe_exporter_status).
PROBE_UP = "up"                    # /metrics answered with HTTP 200
PROBE_REFUSED = "refused"          # node is up, but nothing listens on the port
PROBE_UNREACHABLE = "unreachable"  # no route to host / name not resolved: node is down
PROBE_TIMEOUT = "timeout"          # no answer in time: node down, hung or overloaded
PROBE_ERROR = "error"              # something answered, but not with HTTP 200

_UNREACHABLE_ERRNOS = {errno.EHOSTUNREACH, errno.ENETUNREACH,
                       errno.EHOSTDOWN, errno.ENETDOWN}

# Exporters are probed directly, never through a proxy: with http_proxy set
# in the environment the answer would describe the proxy, not the node.
_DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def probe_exporter_status(node, port, timeout=5):
    """Probe http://<node><suffix>:<port>/metrics and return one of the
    PROBE_* results. PROBE_REFUSED is the only one that means "the node is
    there but the exporter is not" (e.g. the node was rebuilt)."""
    url = "http://%s/metrics" % target_address(node, port)
    try:
        with _DIRECT.open(url, timeout=timeout) as resp:
            return PROBE_UP if resp.status == 200 else PROBE_ERROR
    except urllib.error.HTTPError:
        return PROBE_ERROR
    except urllib.error.URLError as e:
        reason = e.reason
    except Exception as e:  # e.g. timeout or reset while reading the answer
        reason = e
    if isinstance(reason, ConnectionRefusedError):
        return PROBE_REFUSED
    if isinstance(reason, (socket.timeout, TimeoutError)):
        return PROBE_TIMEOUT
    if isinstance(reason, socket.gaierror):
        return PROBE_UNREACHABLE
    if isinstance(reason, OSError):
        if reason.errno in _UNREACHABLE_ERRNOS:
            return PROBE_UNREACHABLE
        if reason.errno == errno.ETIMEDOUT:
            return PROBE_TIMEOUT
    return PROBE_ERROR


def exporter_responds(node, port, timeout=5):
    """True if http://<node><suffix>:<port>/metrics answers with HTTP 200."""
    return probe_exporter_status(node, port, timeout) == PROBE_UP


def probe_exporter_statuses(nodes, port, workers=32, timeout=5):
    """Return {node: PROBE_* result} for the exporter on port."""
    nodes = list(nodes)
    if not nodes:
        return {}
    with ThreadPoolExecutor(max_workers=min(workers, len(nodes))) as pool:
        results = pool.map(lambda n: probe_exporter_status(n, port, timeout), nodes)
    return dict(zip(nodes, results))


def probe_exporters(nodes, port, workers=32, timeout=5):
    """Return the subset of nodes whose exporter on port responds."""
    statuses = probe_exporter_statuses(nodes, port, workers, timeout)
    return {n for n, status in statuses.items() if status == PROBE_UP}


def load_json(path, default):
    if not os.path.exists(path):
        return default, False
    with open(path) as f:
        return json.load(f), True


def atomic_write(path, content, preserve_from=None):
    """Write content to path atomically (temp file in the same directory +
    rename), copying mode/ownership from preserve_from (default: path)
    if it exists, so readers like Prometheus file_sd never see a partial file.
    """
    preserve_from = preserve_from or path
    dirname = os.path.dirname(path) or "."
    os.makedirs(dirname, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dirname, prefix="." + os.path.basename(path) + ".")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(content)
        if os.path.exists(preserve_from):
            st = os.stat(preserve_from)
            os.chmod(tmp, st.st_mode)
            try:
                os.chown(tmp, st.st_uid, st.st_gid)
            except PermissionError:
                pass
        else:
            os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def save_json(path, data):
    atomic_write(path, json.dumps(data, indent=2, sort_keys=True) + "\n")
