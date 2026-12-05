#!/usr/bin/env python3
"""
Prometheus exporter for AMD GPUs (ORCD MIT), for jobstats.

Modelled on https://github.com/plazonic/nvidia_gpu_prometheus_exporter:
same port (9445), same labels (ordinal, minor_number, uuid, name, GPU_I_ID,
jobid, userid) and the same metric names and units, with the prefix
amd_gpu_ instead of nvidia_gpu_. jobstats can therefore read AMD and
NVIDIA GPUs with the same queries, and AMD nodes go into the existing
gpu_targets.yml scrape job.

Data comes from the AMD SMI library (the Python package `amdsmi` shipped
with ROCm, the same library the `amd-smi` command uses). The Slurm job on
each GPU comes from /run/gpustat/<GPU index>, written by the Slurm prolog
(see slurm/prolog.d/gpustats_helper.sh), as for the NVIDIA exporter.

minor_number is the GPU index as Slurm counts it (SLURM_JOB_GPUS,
GPU_DEVICE_ORDINAL): the position of the GPU in the order of its DRM
render node (/dev/dri/renderD128 = 0, ...), which is the order of the
File= entries in gres.conf. Use --index-by smi for the amd-smi GPU index.

Python 3.6+ stdlib, plus amdsmi.

  amd_gpu_exporter.py                 serve http://:9445/metrics
  amd_gpu_exporter.py --once          print the metrics once and exit
"""

import argparse
import glob
import logging
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn

NAMESPACE = "amd_gpu"
DEFAULT_LISTEN = ":9445"
GPUSTAT_DIR = "/run/gpustat"

# Where ROCm installs the amdsmi Python package, tried if `import amdsmi`
# fails with the default search path.
AMDSMI_PATHS = ["/opt/rocm/share/amd_smi", "/opt/rocm-*/share/amd_smi",
                "/opt/rocm/libexec/amdsmi_cli"]

LABELS = ("ordinal", "minor_number", "uuid", "name", "GPU_I_ID", "jobid", "userid")
ECC_LABELS = ("ordinal", "minor_number", "uuid", "name", "error", "counter")
ERROR_LABELS = ("ordinal", "minor_number", "uuid", "name", "GPU_I_ID")
INFO_LABELS = ("ordinal", "minor_number", "uuid", "name", "bdf", "render_node",
               "hip_id", "compute_partition", "memory_partition")

MIB = 1024 * 1024
KB = 1024
# pcie_bandwidth_inst is documented as GB/s, but amd-smi shows the same
# number as Mb/s, and the values seen on MI355X (1000-3000 under load) are
# far above what a PCIe link carries in GB/s. Follow amd-smi.
MBIT = 1000 ** 2 // 8   # bytes per second in one Mb/s

log = logging.getLogger("amd_gpu_exporter")
amdsmi = None  # module, set by load_amdsmi()


def load_amdsmi(extra_path=None):
    """Import the amdsmi Python package, also looking in the ROCm tree."""
    global amdsmi
    paths = ([extra_path] if extra_path else []) + AMDSMI_PATHS
    try:
        import amdsmi as mod
    except ImportError as first_error:
        mod = None
        for pattern in paths:
            for path in sorted(glob.glob(pattern), reverse=True):
                sys.path.insert(0, path)
                try:
                    import amdsmi as mod
                    break
                except ImportError:
                    sys.path.remove(path)
            if mod:
                break
        if mod is None:
            raise ImportError("cannot import amdsmi (%s); install the ROCm amd-smi "
                              "Python package or pass --amdsmi-path" % first_error)
    amdsmi = mod
    return mod


def error_code(e):
    """Numeric AMD SMI status of an exception (-1 if it has none)."""
    get = getattr(e, "get_error_code", None)
    try:
        return int(get()) if get else -1
    except Exception:
        return -1


def number(value):
    """value as a float, or None if amdsmi reports it as unavailable."""
    if value is None or isinstance(value, (str, bytes)) or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class Metrics(object):
    """Collects samples and renders the Prometheus text format."""

    def __init__(self):
        self.families = {}  # name -> [help, [(labels, value)]], insertion ordered

    def add(self, name, help_text, labels, value):
        value = number(value)
        if value is None:
            return
        family = self.families.setdefault(NAMESPACE + "_" + name, [help_text, []])
        family[1].append((labels, value))

    @staticmethod
    def _escape(value):
        return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')

    def render(self):
        out = []
        for name, (help_text, samples) in self.families.items():
            out.append("# HELP %s %s\n" % (name, help_text))
            out.append("# TYPE %s gauge\n" % name)
            for labels, value in samples:
                if labels:
                    lbl = ",".join('%s="%s"' % (k, self._escape(v)) for k, v in labels)
                    out.append("%s{%s} %s\n" % (name, lbl, repr(value)))
                else:
                    out.append("%s %s\n" % (name, repr(value)))
        return "".join(out)


class Gpu(object):
    """Static identity of one GPU (or GPU partition) as seen by amdsmi."""

    def __init__(self, handle, ordinal):
        self.handle = handle
        self.ordinal = ordinal
        self.minor = str(ordinal)
        self.bdf = self._call(amdsmi.amdsmi_get_gpu_device_bdf, "").lower()
        self.uuid = self._call(amdsmi.amdsmi_get_gpu_device_uuid, "")
        asic = self._call(amdsmi.amdsmi_get_gpu_asic_info, {}) or {}
        self.name = str(asic.get("market_name") or "AMD GPU").strip()
        enum = {}
        if hasattr(amdsmi, "amdsmi_get_gpu_enumeration_info"):
            enum = self._call(amdsmi.amdsmi_get_gpu_enumeration_info, {}) or {}
        self.render = enum.get("drm_render")
        if number(self.render) is None:
            self.render = self._render_from_sysfs()
        hip_id = enum.get("hip_id")
        self.hip_id = "" if number(hip_id) is None else str(hip_id)
        self.compute_partition = self._partition("amdsmi_get_gpu_compute_partition")
        self.memory_partition = self._partition("amdsmi_get_gpu_memory_partition")
        # Like GPU_I_ID for MIG: the partition of a GPU split into several
        # (CPX etc.), empty for a whole GPU (SPX).
        self.instance = ""
        if self.compute_partition and self.compute_partition.upper() != "SPX":
            kfd = self._call(amdsmi.amdsmi_get_gpu_kfd_info, {}) or {}
            part = kfd.get("current_partition_id")
            self.instance = "" if number(part) is None else str(part)

    def _call(self, func, default, *args):
        try:
            return func(self.handle, *args)
        except Exception as e:
            log.debug("%s(gpu %d): %s", func.__name__, self.ordinal, e)
            return default

    def _partition(self, func_name):
        func = getattr(amdsmi, func_name, None)
        value = self._call(func, "") if func else ""
        return value if isinstance(value, str) and value != "N/A" else ""

    def _render_from_sysfs(self):
        nodes = glob.glob("/sys/bus/pci/devices/%s/drm/renderD*" % self.bdf)
        minors = sorted(int(m.group(1)) for m in
                        (re.search(r"renderD(\d+)$", n) for n in nodes) if m)
        return minors[0] if minors else None


def discover(handles, index_by):
    gpus = [Gpu(h, i) for i, h in enumerate(handles)]
    if index_by == "render" and gpus and all(number(g.render) is not None for g in gpus):
        for minor, gpu in enumerate(sorted(gpus, key=lambda g: int(g.render))):
            gpu.minor = str(minor)
    elif index_by == "render" and gpus:
        log.warning("DRM render node unknown for some GPUs; minor_number is the "
                    "amd-smi index instead")
    return gpus


def read_job(gpu, gpustat_dir):
    """(jobid, uid) of the Slurm job on the GPU from /run/gpustat, as
    written by the prolog; ("", "") if the GPU is free."""
    keys = [gpu.uuid, gpu.bdf]
    keys.append("%s.%s" % (gpu.minor, gpu.instance) if gpu.instance else gpu.minor)
    for key in keys:
        if not key:
            continue
        path = os.path.join(gpustat_dir, key)
        try:
            with open(path) as f:
                fields = f.read().split()
        except OSError:
            continue
        if 1 <= len(fields) <= 2 and all(x.isdigit() for x in fields):
            return fields[0], fields[1] if len(fields) == 2 else ""
        log.warning("invalid content in %s: %r", path, " ".join(fields))
        return "", ""
    return "", ""


class Collector(object):
    def __init__(self, args):
        self.args = args
        self.lock = threading.Lock()
        self.initialised = False
        self.gpus = None
        # GPU -> (time, bytes read, bytes written) over XGMI at the last scrape
        self.xgmi_last = {}

    def _init(self):
        if not self.initialised:
            amdsmi.amdsmi_init(amdsmi.AmdSmiInitFlags.INIT_AMD_GPUS)
            self.initialised = True

    def _reset(self):
        try:
            amdsmi.amdsmi_shut_down()
        except Exception:
            pass
        self.initialised = False
        self.gpus = None

    def gpu_list(self):
        """The GPUs, identified once and again only if their number changes
        (e.g. after the partition mode was changed)."""
        self._init()
        handles = amdsmi.amdsmi_get_processor_handles()
        if self.gpus is None or len(self.gpus) != len(handles):
            self.gpus = discover(handles, self.args.index_by)
        return self.gpus

    def collect(self):
        with self.lock:
            start = time.time()
            m = Metrics()
            try:
                gpus = self.gpu_list()
            except Exception as e:
                # e.g. driver reloaded: start again from amdsmi_init next time
                log.error("cannot list GPUs: %s", e)
                self._reset()
                m.add("up", "1 if the GPUs could be listed through AMD SMI", (), 0)
                return m.render()
            m.add("up", "1 if the GPUs could be listed through AMD SMI", (), 1)
            m.add("num_devices", "Number of GPU devices", (), len(gpus))
            for gpu in gpus:
                self._collect_gpu(m, gpu)
            m.add("scrape_duration_seconds", "Time spent collecting the GPU metrics",
                  (), round(time.time() - start, 4))
            return m.render()

    def _collect_gpu(self, m, gpu):
        jobid, userid = read_job(gpu, self.args.gpustat_dir)
        base = (("ordinal", gpu.ordinal), ("minor_number", gpu.minor), ("uuid", gpu.uuid),
                ("name", gpu.name), ("GPU_I_ID", gpu.instance))
        lbl = base + (("jobid", jobid), ("userid", userid))
        errors = []

        def call(func, *args):
            try:
                return func(gpu.handle, *args)
            except Exception as e:
                errors.append(error_code(e))
                log.debug("%s(gpu %s): %s", func.__name__, gpu.minor, e)
                return None

        m.add("info", "Identity of the GPU; the value is always 1",
              tuple(zip(INFO_LABELS, (gpu.ordinal, gpu.minor, gpu.uuid, gpu.name, gpu.bdf,
                                      "" if gpu.render is None else gpu.render, gpu.hip_id,
                                      gpu.compute_partition, gpu.memory_partition))), 1)

        if jobid:
            m.add("jobId", "JobId number of a job currently using this GPU as reported by Slurm",
                  lbl, int(jobid))
        if userid:
            m.add("jobUid", "Uid number of user running jobs on this GPU", lbl, int(userid))

        vram = call(amdsmi.amdsmi_get_gpu_vram_usage) or {}
        used, total = number(vram.get("vram_used")), number(vram.get("vram_total"))
        m.add("memory_used_bytes", "Memory used by the GPU device in bytes", lbl,
              None if used is None else used * MIB)
        m.add("memory_total_bytes", "Total memory of the GPU device in bytes", lbl,
              None if total is None else total * MIB)

        activity = call(amdsmi.amdsmi_get_gpu_activity) or {}
        m.add("duty_cycle", "Percent of time over the past sample period during which "
              "the graphics/compute engine (GFX) was busy", lbl, activity.get("gfx_activity"))
        m.add("memory_activity_percent", "Percent of time the memory controller (UMC) "
              "was busy", lbl, activity.get("umc_activity"))

        power = call(amdsmi.amdsmi_get_power_info) or {}
        watts = None
        for key in ("current_socket_power", "average_socket_power", "socket_power"):
            watts = number(power.get(key))
            if watts:
                break
        m.add("power_usage_milliwatts", "Power usage of the GPU device in milliwatts", lbl,
              None if watts is None else watts * 1000)

        temp = None
        for sensor in ("HOTSPOT", "JUNCTION", "EDGE"):
            kind = getattr(amdsmi.AmdSmiTemperatureType, sensor, None)
            if kind is None:
                continue
            temp = call(amdsmi.amdsmi_get_temp_metric, kind,
                        amdsmi.AmdSmiTemperatureMetric.CURRENT)
            if number(temp) and number(temp) > 0:
                break
        m.add("temperature_celsius", "Temperature of the GPU device (hotspot/junction) "
              "in celsius", lbl, temp)
        vram_kind = getattr(amdsmi.AmdSmiTemperatureType, "VRAM", None)
        if vram_kind is not None:
            mem_temp = call(amdsmi.amdsmi_get_temp_metric, vram_kind,
                            amdsmi.AmdSmiTemperatureMetric.CURRENT)
            if number(mem_temp) and number(mem_temp) > 0:
                m.add("memory_temperature_celsius", "Temperature of the GPU memory (HBM) "
                      "in celsius", lbl, mem_temp)

        for clock_type, clk_name in (("GFX", "graphics"), ("MEM", "mem"), ("SOC", "soc")):
            kind = getattr(amdsmi.AmdSmiClkType, clock_type, None)
            info = call(amdsmi.amdsmi_get_clock_info, kind) if kind is not None else None
            if info:
                m.add("clock", "Clock speed in MHz", lbl + (("type", clk_name),), info.get("clk"))

        if hasattr(amdsmi, "amdsmi_get_gpu_metrics_info"):
            self._collect_traffic(m, gpu, lbl, call(amdsmi.amdsmi_get_gpu_metrics_info) or {})

        ecc = call(amdsmi.amdsmi_get_gpu_total_ecc_count) or {}
        for key, err in (("correctable_count", "corrected"),
                         ("uncorrectable_count", "uncorrected"),
                         ("deferred_count", "deferred")):
            m.add("ecc_errors", "ECC Errors, with labels describing what they are",
                  tuple(zip(ECC_LABELS, (gpu.ordinal, gpu.minor, gpu.uuid, gpu.name,
                                         err, "volatile"))), ecc.get(key))

        self._report_errors(m, base, errors)

    def _collect_traffic(self, m, gpu, lbl, metrics):
        """PCIe and XGMI (the AMD counterpart of NVLink) traffic, from the
        GPU metrics table of the driver (MI300 and later)."""
        pcie = number(metrics.get("pcie_bandwidth_inst"))
        m.add("pcie_total_per_sec", "PCIe bandwidth used by the GPU, both directions, "
              "in bytes per second (the driver reports whole Mb/s)", lbl,
              None if pcie is None else pcie * MBIT)

        def total(key):
            links = metrics.get(key)
            if not isinstance(links, (list, tuple)):
                links = [links]
            values = [number(v) for v in links]
            values = [v for v in values if v is not None]
            return sum(values) * KB if values else None

        read, written = total("xgmi_read_data_acc"), total("xgmi_write_data_acc")
        if read is None or written is None:
            return
        key = (gpu.bdf, gpu.instance)
        now = time.time()
        last = self.xgmi_last.get(key)
        self.xgmi_last[key] = (now, read, written)
        if last is None or now - last[0] < 1:
            return
        seconds = now - last[0]
        if read >= last[1] and written >= last[2]:
            m.add("xgmi_rx_per_sec", "Data received by the GPU over XGMI since the previous "
                  "scrape, in bytes per second", lbl, (read - last[1]) / seconds)
            m.add("xgmi_tx_per_sec", "Data sent by the GPU over XGMI since the previous "
                  "scrape, in bytes per second", lbl, (written - last[2]) / seconds)

    def _report_errors(self, m, base, errors):
        # Metrics a GPU does not support (fan on passively cooled boards, ECC
        # with RAS off, ...) fail with "not supported"; report other errors.
        not_supported = getattr(getattr(amdsmi, "AmdSmiStatus", None), "NOT_SUPPORTED", 2)
        real = [e for e in errors if e != int(not_supported)]
        if real:
            m.add("last_error", "Last error returned while trying to get stats from this GPU",
                  base, real[-1])


class Handler(BaseHTTPRequestHandler):
    collector = None

    def do_GET(self):
        if self.path.split("?")[0] == "/metrics":
            try:
                body = self.collector.collect().encode("utf-8")
                code, ctype = 200, "text/plain; version=0.0.4; charset=utf-8"
            except Exception as e:
                log.exception("collection failed")
                body, code, ctype = ("collection failed: %s\n" % e).encode(), 500, "text/plain"
        elif self.path == "/":
            body = (b"<html><head><title>AMD GPU exporter</title></head><body>"
                    b'<h1>AMD GPU exporter</h1><p><a href="/metrics">Metrics</a></p>'
                    b"</body></html>")
            code, ctype = 200, "text/html"
        else:
            body, code, ctype = b"not found\n", 404, "text/plain"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.address_string(), fmt % args)


class Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def parse_listen(value):
    host, _sep, port = value.rpartition(":")
    return host.strip("[]"), int(port)


def main():
    parser = argparse.ArgumentParser(description="Prometheus exporter for AMD GPUs (jobstats).")
    parser.add_argument("--web.listen-address", dest="listen", default=DEFAULT_LISTEN,
                        help="address to listen on (default: %s)" % DEFAULT_LISTEN)
    parser.add_argument("--gpustat-dir", default=GPUSTAT_DIR,
                        help="where the Slurm prolog records the job of each GPU "
                             "(default: %s)" % GPUSTAT_DIR)
    parser.add_argument("--index-by", choices=("render", "smi"), default="render",
                        help="minor_number: Slurm GPU index from the DRM render node "
                             "order (default), or the amd-smi GPU index")
    parser.add_argument("--amdsmi-path", default=None,
                        help="directory holding the amdsmi Python package, if it is "
                             "not found otherwise")
    parser.add_argument("--once", action="store_true",
                        help="print the metrics once and exit (for testing)")
    parser.add_argument("--debug", action="store_true", help="log every failed AMD SMI call")
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    try:
        load_amdsmi(args.amdsmi_path)
    except ImportError as e:
        log.error("%s", e)
        return 1

    collector = Collector(args)
    if args.once:
        sys.stdout.write(collector.collect())
        return 0

    try:
        gpus = collector.gpu_list()
    except Exception as e:
        log.error("cannot initialise AMD SMI: %s", e)
        return 1
    for gpu in gpus:
        log.info("GPU %s (amd-smi %d): %s %s render %s uuid %s%s", gpu.minor, gpu.ordinal,
                 gpu.bdf, gpu.name, gpu.render, gpu.uuid,
                 " partition %s" % gpu.instance if gpu.instance else "")

    Handler.collector = collector
    host, port = parse_listen(args.listen)
    server = Server((host, port), Handler)
    log.info("listening on %s:%d", host or "*", port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        collector._reset()
    return 0


if __name__ == "__main__":
    sys.exit(main())
