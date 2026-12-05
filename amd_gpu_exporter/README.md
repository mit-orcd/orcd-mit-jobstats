# AMD GPU exporter for jobstats

Prometheus exporter for AMD GPUs (e.g. MI355X), so that `jobstats` reports
GPU utilization, GPU memory, power and temperature for jobs on AMD nodes the
same way it does for NVIDIA nodes.

It is modelled on [plazonic/nvidia_gpu_prometheus_exporter](https://github.com/plazonic/nvidia_gpu_prometheus_exporter),
the exporter on the NVIDIA nodes:

- same port, **9445**, so AMD nodes go into the existing `gpu_targets.yml`
  and Prometheus scrape job, and the target sync on core025 adds them like
  any other GPU node;
- same labels: `ordinal`, `minor_number`, `uuid`, `name`, `GPU_I_ID`,
  `jobid`, `userid`;
- same metric names and units, prefixed `amd_gpu_` instead of `nvidia_gpu_`;
- same source for the job of each GPU: `/run/gpustat/<GPU index>`, written
  by the Slurm prolog.

`jobstats.py` queries both prefixes, so no setting changes are needed.

An AMD node runs up to two exporters. Port 9445 is the same port the NVIDIA
exporter uses on the NVIDIA nodes; a node runs one or the other, so they do
not clash, and the port must stay 9445 for the target sync and `autodeploy/`.

| Exporter | Service | Port | Metrics | In the `jobstats` report |
|----------|---------|------|---------|--------------------------|
| `amd_gpu_exporter.py` (this directory) | `amd-gpu-exporter` | 9445 | `amd_gpu_*` | GPU utilization and memory, DRAM BW, Power, Temp, PCIe, XGMI |
| AMD Device Metrics Exporter (optional) | `amd-device-metrics-exporter` | 9446 | `gpu_prof_*` | SM, OCC, TC, 16/32/64-bit Ops |

To set up a node, use the [Ansible playbook](#deploy-with-ansible) or the
steps by hand ([first exporter](#install-by-hand-on-one-node),
[second exporter](#amd-device-metrics-exporter-sm-occ-tc-ops)).

Data comes from the AMD SMI library through its Python package `amdsmi`,
which ROCm installs and the `amd-smi` command uses. The exporter is one
Python file (Python 3.6+, stdlib + `amdsmi`).

## Files

- `amd_gpu_exporter.py` — the exporter
- `amd-gpu-exporter.service` — systemd unit (expects the script in `/opt/amd-gpu-exporter/`)
- `slurm/prolog.d/gpustats_helper.sh`, `slurm/epilog.d/gpustats_helper.sh` —
  record which job uses which GPU. Same as upstream jobstats, but they also
  work on AMD nodes (see below), so they can replace the upstream ones on
  every GPU node.
- `device_metrics/`, `slurm/*/amd_dme_helper.sh` — optional AMD Device
  Metrics Exporter for the SM, occupancy, matrix core and Ops columns (see
  [below](#amd-device-metrics-exporter-sm-occ-tc-ops))
- `ansible/` — playbook that deploys both exporters (see
  [Deploy with Ansible](#deploy-with-ansible))
- `benchmark/` — MI355X benchmark job and shared RVS install

## Metrics

| Metric | Unit | From (AMD SMI) | NVIDIA equivalent |
|--------|------|----------------|-------------------|
| `amd_gpu_duty_cycle` | % | GFX activity (`amd-smi` "GFX-Uti") | `nvidia_gpu_duty_cycle` |
| `amd_gpu_memory_used_bytes` | bytes | VRAM used | `nvidia_gpu_memory_used_bytes` |
| `amd_gpu_memory_total_bytes` | bytes | VRAM total | `nvidia_gpu_memory_total_bytes` |
| `amd_gpu_power_usage_milliwatts` | mW | socket power | `nvidia_gpu_power_usage_milliwatts` |
| `amd_gpu_temperature_celsius` | °C | hotspot (junction) temperature | `nvidia_gpu_temperature_celsius` |
| `amd_gpu_memory_activity_percent` | % | memory controller (UMC) activity (`amd-smi` "Mem-Uti") | — |
| `amd_gpu_memory_temperature_celsius` | °C | HBM temperature | — |
| `amd_gpu_clock{type}` | MHz | `graphics`, `mem`, `soc` clocks | `nvidia_gpu_clock` |
| `amd_gpu_ecc_errors{error,counter}` | count | corrected/uncorrected/deferred since driver load (`counter="volatile"`) | `nvidia_gpu_ecc_errors` |
| `amd_gpu_jobId`, `amd_gpu_jobUid` | | `/run/gpustat` | `nvidia_gpu_jobId`, `nvidia_gpu_jobUid` |
| `amd_gpu_last_error` | AMD SMI status | a call failed this scrape (not for "not supported") | `nvidia_gpu_last_error` |
| `amd_gpu_num_devices`, `amd_gpu_up` | | number of GPUs; 0 if AMD SMI fails | `nvidia_gpu_num_devices` |
| `amd_gpu_info{bdf,render_node,hip_id,...}` | 1 | identity of each GPU, for checking the index mapping | — |
| `amd_gpu_pcie_total_per_sec` | bytes/s | PCIe bandwidth, both directions (driver reports whole Mb/s, as `amd-smi` shows it; AMD's API docs say GB/s) | `nvidia_gpu_pcie_rx/tx_per_sec` |
| `amd_gpu_xgmi_rx_per_sec`, `amd_gpu_xgmi_tx_per_sec` | bytes/s | XGMI data read/written, all links, since the previous scrape | `nvidia_gpu_nvlink_total_rx/tx_per_sec` |

The XGMI rates appear from the second scrape on.

## Detailed GPU metrics in jobstats

`jobstats` uses duty cycle and memory for every AMD GPU job. The detailed
GPU metrics of `config.py` (`GPU_METRICS`) come from:

| Column | AMD source |
|--------|------------|
| SM | `gpu_prof_simd_utilization`: fraction of time the SIMDs were busy (Device Metrics Exporter) |
| OCC | `gpu_prof_occupancy_percent` (Device Metrics Exporter) |
| TC | `gpu_prof_tensor_active_percent`: matrix core (MFMA) utilization (Device Metrics Exporter) |
| DRAM BW | `amd_gpu_memory_activity_percent` (this exporter) |
| Power, Temp | this exporter |
| PCIe Total | `amd_gpu_pcie_total_per_sec` (AMD only; AMD has no received/sent split) |
| NVLink Recv/Sent | XGMI, `amd_gpu_xgmi_rx/tx_per_sec` |
| 16-bit Ops, 32-bit Ops, 64-bit Ops | share of `gpu_prof_total_16/32/64_ops` in all operations of the job (AMD only, Device Metrics Exporter; see below) |
| INT, FP16, FP32, FP64 | not available on AMD GPUs |

Columns without data for a job are left out of its report, so without the
Device Metrics Exporter an AMD job shows DRAM BW, Power, Temp and the
traffic table.

The columns need `jobstats.py`, `config.py` and `output_formatters.py` of
this repo on the hosts that run `jobstats` (admin001, and slurm003, where
the Slurm epilog stores the summary of each job).

### AMD Device Metrics Exporter (SM, OCC, TC, Ops)

These come from hardware performance counters, which the AMD SMI library
does not read. AMD's [Device Metrics Exporter](https://instinct.docs.amd.com/projects/device-metrics-exporter/en/latest/)
reads them through rocprofiler when its profiler metrics are on. It runs
next to this exporter, on port **9446**, and labels each GPU's series with
the Slurm job (`job_id`, from AMD's own prolog/epilog).

Caveats:

- The hardware allows one profiler per GPU at a time. AMD advises turning
  the profiler metrics off while users profile their applications
  (`rocprofv3`, `rocprof-compute`); set `"ProfilerMetrics": {"all": false}`
  in the config on such nodes (reloaded within a minute).
- On MI355X (gfx950) the counters read 0 with builds before AMD's fix of
  April 2026. Image v1.5.4 works on node6100-c1. On an idle GPU all
  `gpu_prof_*` values are 0, so check them while a job runs.
- `jobstats` takes the GPU of each series from `gpu_id` (the `amd-smi`
  index). It matches `minor_number` when the render-node order equals the
  `amd-smi` order, as on node6100-c1 (compare the exporter's startup log).

Files in `device_metrics/` and `slurm/`:

- `config.json` — only the profiler fields, port 9446, profiler on
- `amd-device-metrics-exporter.service` — runs AMD's container image with
  Apptainer
- `slurm/prolog.d/amd_dme_helper.sh`, `slurm/epilog.d/amd_dme_helper.sh` —
  run AMD's Slurm scripts, only on nodes where `/var/run/exporter` exists,
  so they can go into the `prolog.d`/`epilog.d` shared by all nodes

Install on an AMD node, as root. AMD ships the exporter as a container
image and as an Ubuntu package (`amdgpu-exporter`, which puts its Slurm
scripts in `/usr/local/etc/metrics/slurm/`). The nodes are Rocky 8
systemd-nspawn containers without podman, so the image is unpacked into a
directory and run with Apptainer:

```bash
mkdir -p /etc/amd-device-metrics /db/amd-device-metrics /opt/amd-device-metrics
apptainer build --sandbox /opt/amd-device-metrics/rootfs \
    docker://rocm/device-metrics-exporter:v1.5.4
cp device_metrics/config.json /etc/amd-device-metrics/
R=https://raw.githubusercontent.com/ROCm/device-metrics-exporter/main/debian/usr/local/etc/metrics/slurm
curl -fsSL -o /db/amd-device-metrics/slurm-prolog.sh $R/slurm-prolog.sh
curl -fsSL -o /db/amd-device-metrics/slurm-epilog.sh $R/slurm-epilog.sh
chmod 755 /db/amd-device-metrics/slurm-*.sh
cp device_metrics/amd-device-metrics-exporter.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now amd-device-metrics-exporter
curl -s localhost:9446/metrics | grep '^gpu_prof_' | head
```

The image tag must exist on
[Docker Hub](https://hub.docker.com/r/rocm/device-metrics-exporter/tags);
the node needs access to docker.io for the build. The image waits 10
seconds before its server answers. Copy the files to the node (`scp`)
instead of pasting them into an editor.

Then put the two `amd_dme_helper.sh` scripts into the cluster's
`prolog.d` and `epilog.d`, next to `gpustats_helper.sh`. Check while a GPU
job runs on the node:

```bash
ls /run/exporter/                    # one file per GPU of the job
curl -s localhost:9446/metrics | grep '^gpu_prof_' | grep 'gpu_id="0"' \
  | awk '$NF != 0' | sed 's/{[^}]*job_id="\([0-9]*\)"[^}]*}/ job=\1/'
```

The values must be above 0 and carry the job. An empty `/run/exporter/`
during a job means the prolog script did not run or does not find AMD's
`slurm-prolog.sh`.

Last, add a scrape job on core025 (a separate
targets file, so the target sync for `gpu_targets.yml` leaves it alone):

```yaml
  - job_name: amd_device_metrics
    file_sd_configs:
      - files: ['/db/prometheus/targets/amd_dme_targets.yml']
```

```yaml
# /db/prometheus/targets/amd_dme_targets.yml
- targets:
    - 'node6100-c1.inband:9446'
```

### FP16, FP32, FP64 and INT

AMD has no INT counterpart, and no counterpart of the NVIDIA FP columns
(the percentage of time each floating-point pipeline was active). The
Device Metrics Exporter gives `gpu_prof_total_16_ops`, `_32_ops` and
`_64_ops`: the number of operations of each width in a sampling window,
with no documented maximum, so they cannot be turned into a utilization.

`jobstats` shows them in three AMD-only columns, `16-bit Ops`,
`32-bit Ops` and `64-bit Ops`: the share of each width in all the
operations the GPU ran during the job (the three add up to 100%). They
tell which precision a code mostly runs in, not how busy the GPU was.

## GPU index (`minor_number`)

`jobstats` lists GPUs by `minor_number`, and the prolog writes
`/run/gpustat/<index>` with the GPU index Slurm gives the job
(`SLURM_JOB_GPUS`, `GPU_DEVICE_ORDINAL`). Slurm numbers the GPUs of a node
in the order of their device files in `gres.conf` (`/dev/dri/renderD128`,
`renderD129`, ...), so the exporter sets `minor_number` to the position of
the GPU's render node in that order. That is usually also the `amd-smi`
GPU index, but not guaranteed; the exporter logs both at startup:

```
GPU 0 (amd-smi 0): 0000:0b:00.0 AMD Instinct MI355X render 128 uuid ...
```

`--index-by smi` uses the `amd-smi` index instead.

## Install (by hand, on one node)

On the AMD node, as root:

```bash
# 1. amdsmi must import with the python3 that runs the exporter
python3 -c 'import amdsmi; print(amdsmi.__file__)' \
  || ls -d /opt/rocm*/share/amd_smi          # the exporter also looks here

# 2. exporter
mkdir -p /opt/amd-gpu-exporter
cp amd_gpu_exporter.py /opt/amd-gpu-exporter/
/usr/bin/python3 /opt/amd-gpu-exporter/amd_gpu_exporter.py --once | grep -E 'duty_cycle|memory_used|num_devices'
cp amd-gpu-exporter.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now amd-gpu-exporter.service
journalctl -u amd-gpu-exporter.service        # one line per GPU: Slurm index, amd-smi index, BDF
curl -s localhost:9445/metrics | grep -c '^amd_gpu_'
```

If `amdsmi` is somewhere else, add `--amdsmi-path <dir>` to `ExecStart`
(`systemctl edit amd-gpu-exporter.service`). If the node's firewall
filters ports, open 9445 to the Prometheus server (core025).

### Slurm prolog/epilog

The job labels need the prolog/epilog scripts. Compare with what the node
runs today (`scontrol show config | grep -i -E 'prolog|epilog'`):

- If the node already runs upstream's `gpustats_helper.sh`, it works as is
  on AMD nodes: it writes `/run/gpustat/<index>` from `GPU_DEVICE_ORDINAL`
  and only fails, harmlessly, at the `nvidia-smi` step. It does rely on
  Slurm setting `GPU_DEVICE_ORDINAL` for AMD GPUs, which depends on the
  `gres.conf` flags.
- The scripts here also read `SLURM_JOB_GPUS` and `ROCR_VISIBLE_DEVICES`,
  skip `nvidia-smi` where it is not installed, and behave the same as
  upstream on NVIDIA nodes. Install them in place of upstream's.

### Check

1. In a job on the node, e.g. `srun -w node6100-c1 --gres=gpu:mi355x:2 --pty bash`:

   ```bash
   cat /run/gpustat/*                      # "<jobid> <uid>" for the job's 2 GPUs
   curl -s localhost:9445/metrics | grep '^amd_gpu_jobId'
   ```

   The `minor_number` of the two `amd_gpu_jobId` lines must be the indices
   in `$SLURM_JOB_GPUS` (printed by `scontrol show job -d <jobid>` as
   `GRES=gpu:mi355x:2(IDX:...)`). Run something on one GPU
   (`HIP_VISIBLE_DEVICES=0 ...`) and check that its `amd_gpu_duty_cycle`
   rises, i.e. that the index points at the GPU the job really has.
2. On core025, the node appears in `gpu_targets.yml` within an hour (it has
   `gpu` GRES and port 9445 answers), or add `'node6100-c1.inband:9445'` by
   hand. In Prometheus: `amd_gpu_duty_cycle{instance=~"node6100-c1.*"}`.
3. After a GPU job of a few minutes: `jobstats -d <jobid>` — the GPU queries
   contain `amd_gpu_...` and the report shows GPU utilization and memory.

## Deploy with Ansible

`ansible/deploy_amd_exporters.yml` sets up both exporters on the nodes of
the inventory group `amd_gpu_nodes`. It installs the files of this
directory, so run it from a checkout of the repo.

| Exporter | Port | The playbook installs |
|----------|------|-----------------------|
| `amd-gpu-exporter` | 9445 | `/opt/amd-gpu-exporter/amd_gpu_exporter.py`, the systemd unit |
| `amd-device-metrics-exporter` | 9446 | `/etc/amd-device-metrics/config.json`, AMD's image unpacked in `/opt/amd-device-metrics/rootfs`, the systemd unit, AMD's Slurm scripts in `/db/amd-device-metrics/` |

The nodes need ROCm with the `amdsmi` Python package and, for the second
exporter, `/usr/bin/apptainer` and access to docker.io and
raw.githubusercontent.com (first run and image upgrades only).

```bash
cd amd_gpu_exporter/ansible
cp inventory.example.ini inventory.ini        # list the AMD GPU nodes
ansible-playbook -i inventory.ini deploy_amd_exporters.yml --check --diff
ansible-playbook -i inventory.ini deploy_amd_exporters.yml
```

Each run restarts an exporter only when one of its files changed, and
fails for a node when an exporter does not work there: the first one must
list the GPUs (`amd_gpu_exporter.py --once`) and answer on 9445, the second
must serve `gpu_prof_*` metrics on 9446.

Parts of a run:

| Option | Effect |
|--------|--------|
| `--limit node6100-c1` | only this node |
| `--tags amd_gpu_exporter` | only the exporter on 9445 |
| `--tags amd_dme` | only the Device Metrics Exporter on 9446 |
| `--tags slurm_scripts` | only `amd_dme_helper.sh` (needs the two directories below) |
| `--tags prometheus` | only the targets file on the Prometheus server |

Variables, set in the inventory or with `-e`:

| Variable | Default | Meaning |
|----------|---------|---------|
| `amd_dme_enabled` | `true` | `false` (for all nodes or one host) deploys only the exporter on 9445 |
| `amd_dme_version` | `v1.5.4` | tag of `rocm/device-metrics-exporter`; a new value unpacks the new image and restarts the service |
| `slurm_prolog_dir`, `slurm_epilog_dir` | empty | the `prolog.d` and `epilog.d` directories on the nodes; when set, `amd_dme_helper.sh` is installed there |
| `prometheus_targets_dir` | `/db/prometheus/targets` | where `amd_dme_targets.yml` is written |

A new image is unpacked next to the one in use and swapped in only after
the download worked. The unpacked version is recorded in
`/opt/amd-device-metrics/image-version`.

With a group `prometheus` in the inventory (core025), the playbook also
writes `amd_dme_targets.yml` with every node of `amd_gpu_nodes` that has
the second exporter. It replaces the whole file. Leave the group out to
keep editing the file by hand.

Not done by the playbook:

- `gpustats_helper.sh` in the cluster's `prolog.d`/`epilog.d` (see
  [Slurm prolog/epilog](#slurm-prologepilog)); every GPU node needs it.
- The `amd_device_metrics` scrape job in the Prometheus configuration on
  core025 (once, see [above](#amd-device-metrics-exporter-sm-occ-tc-ops)).
- Port 9445 in `gpu_targets.yml`: the target sync on core025 adds the node
  within an hour of the port answering.
- The `jobstats` files on admin001 and slurm003.

node6100-c1 was set up by hand. There the first run switches the service
from the script in `/db/amd-gpu-exporter/` to the copy in
`/opt/amd-gpu-exporter/` (the unit of this repo) and unpacks the image
again. To keep the image that is there, record its version before the run:

```bash
echo v1.5.4 > /opt/amd-device-metrics/image-version
```

### autodeploy

The automation in `autodeploy/` deploys the NVIDIA exporter with salt to
every node with `gpu` GRES whose port 9445 does not answer yet. Once this
exporter runs on an AMD node, port 9445 answers and admin001 records the
node as deployed without running salt. An AMD node on RHEL/Rocky without
this exporter would still be sent the NVIDIA salt state, so run the
playbook on a new AMD node before admin001 gets to it. Telling AMD from
NVIDIA GPU nodes in `autodeploy/` is still to be done; see
`autodeploy/PLAN-amd-gpu-exporter.md`.

## Troubleshooting

| Symptom | Cause |
|---------|-------|
| `systemctl enable` says `Invalid argument`, the journal `Missing '='` | The unit file was damaged when pasted (e.g. `Unit]` in line 1). Copy it with `scp`. |
| `Failed at step EXEC spawning /usr/bin/podman` | An old unit of the Device Metrics Exporter; install the one of this repo, which uses Apptainer. |
| `MANIFEST_UNKNOWN` from `apptainer build` | The image tag does not exist on Docker Hub. |
| Port 9446 answers but every `gpu_prof_*` value is 0 and `job_id=""` | No job is running on the GPUs. Check again during a job. |
| `job_id=""` during a job | `/run/exporter/` is empty: `amd_dme_helper.sh` is not in the `prolog.d`, or AMD's `slurm-prolog.sh` is not in `/db/amd-device-metrics/`. |
| Nothing listens on 9446, or the exporter listens on 5000 | The service is not running (`journalctl -u amd-device-metrics-exporter`), or `/etc/amd-device-metrics/config.json` is missing or not valid JSON. |
| `jobstats` shows no GPU data for an AMD job | Port 9445 does not answer on the node, or the node is not in `gpu_targets.yml`. `amd_gpu_exporter.py` must listen on 9445, not 9446. |
| SM, OCC, TC or the Ops columns are missing | The node is not in `amd_dme_targets.yml`, the `amd_device_metrics` scrape job is missing, or `jobstats` is an older version. `jobstats -d <jobid>` prints the queries. |
| PCIe Total of tens of GB/s or more | An exporter from before the unit fix (the driver value is Mb/s). Samples already stored keep the old values. |

## Benchmark

`benchmark/mi355x_benchmark.sbatch` loads all GPUs of the job with AMD's
tools: the ROCm Validation Suite MI355X configurations (`gst_single.conf`
GEMM stress, `babel.conf` HBM bandwidth), or `hipblaslt-bench` FP8 GEMM when
RVS is not installed. It doubles as an end-to-end test of this exporter and
`jobstats`.

ROCm Core (`/opt/rocm/core-10.2`) does not include RVS or `hipblaslt-bench`.
`benchmark/install_rvs_shared.sh` installs AMD's RVS tarball once into a
shared directory (default `/db/rocm/rvs/rvs-<version>`, plus a `current`
link), which the sbatch script uses on every AMD node. Each node still needs
ROCm Core 10.x and the `pciutils-libs` and `numactl-libs` RPMs.

```
benchmark/install_rvs_shared.sh                  # on a host with internet and /db
source /db/rocm/rvs/current/env.sh && rvs -g     # on an AMD node
sbatch -w node6100-c1 benchmark/mi355x_benchmark.sbatch
sbatch --export=ALL,BENCH=hipblaslt,DURATION=600 benchmark/mi355x_benchmark.sbatch
```

## Options

```
--web.listen-address ADDR   listen address (default :9445)
--gpustat-dir DIR           job records from the prolog (default /run/gpustat)
--index-by render|smi       minor_number from render node order (default) or amd-smi index
--amdsmi-path DIR           directory with the amdsmi Python package
--once                      print the metrics once and exit
--debug                     log every failed AMD SMI call
```

GPUs split into partitions (CPX/DPX compute partition modes) show up as one
GPU per partition, with the partition in `GPU_I_ID`; this is untested.
