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
  Metrics Exporter for the SM, occupancy and matrix core columns (see
  [below](#amd-device-metrics-exporter-sm-occ-tc))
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
| `amd_gpu_pcie_total_per_sec` | bytes/s | PCIe bandwidth, both directions (driver reports whole GB/s) | `nvidia_gpu_pcie_rx/tx_per_sec` |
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
| INT, FP16, FP32, FP64 | not available yet (see below) |

Columns without data for a job are left out of its report, so without the
Device Metrics Exporter an AMD job shows DRAM BW, Power, Temp and the
traffic table.

### AMD Device Metrics Exporter (SM, OCC, TC)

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
  April 2026; check that `gpu_prof_simd_utilization` is above 0 under load.
- `jobstats` takes the GPU of each series from `gpu_id` (the `amd-smi`
  index). It matches `minor_number` when the render-node order equals the
  `amd-smi` order, as on node6100-c1 (compare the exporter's startup log).

Files in `device_metrics/` and `slurm/`:

- `config.json` — only the profiler fields, port 9446, profiler on
- `amd-device-metrics-exporter.service` — runs AMD's container with podman
- `slurm/prolog.d/amd_dme_helper.sh`, `slurm/epilog.d/amd_dme_helper.sh` —
  run AMD's Slurm scripts, only on nodes where `/var/run/exporter` exists,
  so they can go into the `prolog.d`/`epilog.d` shared by all nodes

Install on an AMD node, as root (podman; AMD also ships an Ubuntu package,
`amdgpu-exporter`, which puts its Slurm scripts in
`/usr/local/etc/metrics/slurm/`):

```bash
mkdir -p /etc/amd-device-metrics /db/amd-device-metrics
cp device_metrics/config.json /etc/amd-device-metrics/
R=https://raw.githubusercontent.com/ROCm/device-metrics-exporter/main/debian/usr/local/etc/metrics/slurm
curl -fsSL -o /db/amd-device-metrics/slurm-prolog.sh $R/slurm-prolog.sh
curl -fsSL -o /db/amd-device-metrics/slurm-epilog.sh $R/slurm-epilog.sh
chmod 755 /db/amd-device-metrics/slurm-*.sh
cp device_metrics/amd-device-metrics-exporter.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now amd-device-metrics-exporter
curl -s localhost:9446/metrics | grep '^gpu_prof_' | head
```

Then put the two `amd_dme_helper.sh` scripts into the cluster's
`prolog.d` and `epilog.d`, and add a scrape job on core025 (a separate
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

AMD has no INT counterpart. For FP, the Device Metrics Exporter gives
`gpu_prof_total_16_ops`, `_32_ops` and `_64_ops` (numbers of operations,
not a percentage). The config exports them so their behaviour on MI355X
can be checked; `jobstats` would then show them as a percentage of the
GPU's peak rate.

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

## Deployment to more nodes

The automation in `autodeploy/` deploys the NVIDIA exporter with salt to
every node with `gpu` GRES whose port 9445 does not answer yet. Once this
exporter runs on an AMD node, port 9445 answers and admin001 records the
node as deployed without running salt. An AMD node on RHEL/Rocky without
this exporter would still be sent the NVIDIA salt state; a salt state for
this exporter (and telling AMD from NVIDIA GPU nodes in `autodeploy/`) is
still to be done. See `autodeploy/PLAN-amd-gpu-exporter.md`.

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
