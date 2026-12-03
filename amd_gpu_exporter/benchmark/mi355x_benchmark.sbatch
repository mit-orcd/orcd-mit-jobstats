#!/bin/bash
#SBATCH --job-name=mi355x-benchmark
#SBATCH --partition=mit_testing
#SBATCH --nodes=1
#SBATCH --gres=gpu:mi355x:8
#SBATCH --cpus-per-task=32
#SBATCH --mem=256G
#SBATCH --time=01:00:00
#SBATCH --output=mi355x-benchmark-%j.out
#
# GPU benchmark for AMD Instinct MI355X nodes, using AMD's own tools from ROCm:
#
#   rvs   - ROCm Validation Suite with its MI355X configurations
#           (conf/MI355X/gst_single.conf: GEMM stress, reports GFLOPS;
#            conf/MI355X/babel.conf: HBM bandwidth, BabelStream);
#   hipblaslt-bench - FP8 GEMM (AMD quotes ~2750 TFLOPS for 4096^3 and
#           ~3130 TFLOPS for 8192^3 on one MI355X with ROCm 7.1).
#
# All GPUs of the job are loaded at the same time for DURATION seconds, so
# the run also shows up in the GPU exporter and in `jobstats <jobid>`.
#
#   sbatch mi355x_benchmark.sbatch                       # 8 GPUs, auto tool
#   sbatch -w node6100-c1 mi355x_benchmark.sbatch
#   sbatch --gres=gpu:mi355x:2 mi355x_benchmark.sbatch   # fewer GPUs
#   sbatch --export=ALL,BENCH=hipblaslt,DURATION=600 mi355x_benchmark.sbatch
#
# RVS_HOME: shared RVS install (default /db/rocm/rvs/current, see
#           install_rvs_shared.sh); falls back to /opt/rocm/extras-*
# BENCH:    auto (rvs if installed, else hipblaslt), rvs, hipblaslt
# DURATION: seconds of GEMM load per test (default 300)
# BABEL:    1 to also run the RVS memory bandwidth test (default 1)

BENCH=${BENCH:-auto}
DURATION=${DURATION:-300}
BABEL=${BABEL:-1}
# shared RVS install made by install_rvs_shared.sh
RVS_HOME=${RVS_HOME:-/db/rocm/rvs/current}

# ROCm Core: ROCm 10 installs into /opt/rocm/core-10.x, older ones into /opt/rocm
if [[ -z ${ROCM_PATH:-} ]]; then
    for d in /opt/rocm/core-* /opt/rocm; do
        if [[ -d $d/lib ]]; then ROCM_PATH=$d; break; fi
    done
fi
export ROCM_PATH=${ROCM_PATH:-/opt/rocm}
if [[ -f $RVS_HOME/env.sh ]]; then
    source "$RVS_HOME/env.sh"
else
    for d in /opt/rocm/extras-*; do
        [[ -x $d/bin/rvs ]] && export EXTRAS_PATH=$d
    done
    export PATH=${EXTRAS_PATH:+$EXTRAS_PATH/bin:}$ROCM_PATH/bin:$PATH
    export LD_LIBRARY_PATH=${EXTRAS_PATH:+$EXTRAS_PATH/lib:}$ROCM_PATH/lib:$ROCM_PATH/lib/llvm/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}
fi
RVS=$(command -v rvs || echo "$ROCM_PATH/bin/rvs")
RVS_CONF=$(dirname "$RVS")/../share/rocm-validation-suite/conf/MI355X
HIPBLASLT_BENCH=$(command -v hipblaslt-bench || echo "$ROCM_PATH/bin/hipblaslt-bench")

set -uo pipefail
section() { echo; echo "=== $(date '+%F %T') $*"; }

section "job $SLURM_JOB_ID on $(hostname -s)"
echo "SLURM_JOB_GPUS=${SLURM_JOB_GPUS:-}  ROCR_VISIBLE_DEVICES=${ROCR_VISIBLE_DEVICES:-}"
echo "GPU records for the exporter (/run/gpustat):"
grep -H . /run/gpustat/* 2>/dev/null || echo "  none - jobstats will show no GPU data for this job"
command -v amd-smi >/dev/null && amd-smi list 2>/dev/null | grep -E '^GPU|BDF|UUID'

# GPUs visible to the job (Slurm restricts them; numbered 0..n-1 inside the job)
if [[ -n ${ROCR_VISIBLE_DEVICES:-} ]]; then
    NGPUS=$(tr ',' '\n' <<<"$ROCR_VISIBLE_DEVICES" | grep -c .)
else
    NGPUS=${SLURM_GPUS_ON_NODE:-8}
fi
echo "GPUs in this job: $NGPUS"

if [[ $BENCH == auto ]]; then
    if [[ -x $RVS && -d $RVS_CONF ]]; then BENCH=rvs
    elif [[ -x $HIPBLASLT_BENCH ]]; then BENCH=hipblaslt
    else
        echo "ERROR: neither $RVS (with $RVS_CONF) nor $HIPBLASLT_BENCH is installed."
        echo "Install RVS into $RVS_HOME with install_rvs_shared.sh (or set RVS_HOME)."
        exit 1
    fi
fi
OUT=${SLURM_SUBMIT_DIR:-.}/mi355x-benchmark-$SLURM_JOB_ID
mkdir -p "$OUT"
rc=0

run_rvs() {
    [[ -x $RVS && -f $RVS_CONF/gst_single.conf ]] || { echo "ERROR: $RVS_CONF/gst_single.conf not found"; return 1; }
    "$RVS" --version
    "$RVS" -g

    # GEMM stress: first action of the MI355X config, all GPUs in parallel,
    # DURATION seconds. -s all would run every action (each DURATION long).
    section "RVS GST (GEMM stress), $DURATION s, all GPUs in parallel"
    "$RVS" -c "$RVS_CONF/gst_single.conf" -s 0 -p true -t "$DURATION" \
           -j "$OUT/rvs_gst.json" | tee "$OUT/rvs_gst.log" || rc=1
    echo "--- GFLOPS per GPU (RVS GPU id), target met:"
    grep 'met:' "$OUT/rvs_gst.log" \
        | sed -E 's/.*\[GPU:: *([0-9]+)\] GFLOPS ([0-9]+).*met: *([A-Z]+).*/  GPU \1: \2 GFLOPS \3/'

    if [[ $BABEL == 1 && -f $RVS_CONF/babel.conf ]]; then
        # one GPU after the other: BabelStream also holds its arrays in host
        # memory, and 8 GPUs at once ran out of a 64 GB job allocation
        section "RVS BABEL (HBM bandwidth, BabelStream), one GPU at a time"
        "$RVS" -c "$RVS_CONF/babel.conf" -p false -j "$OUT/rvs_babel.json" \
            | tee "$OUT/rvs_babel.log" || rc=1
    fi
}

run_hipblaslt() {
    [[ -x $HIPBLASLT_BENCH ]] || { echo "ERROR: $HIPBLASLT_BENCH not found"; return 1; }
    # FP8 (E4M3) inputs, BF16 output, FP32 accumulation, as in AMD's MI355X
    # blog. One process per GPU, repeated until DURATION has passed.
    local size=8192 end=$((SECONDS + DURATION)) pids=()
    section "hipblaslt-bench FP8 GEMM ${size}^3, $DURATION s, $NGPUS GPUs in parallel"
    for ((g = 0; g < NGPUS; g++)); do
        (
            while ((SECONDS < end)); do
                HIP_VISIBLE_DEVICES=$g "$HIPBLASLT_BENCH" \
                    --a_type f8_r --b_type f8_r --c_type bf16_r --d_type bf16_r \
                    --compute_type f32_r --scale_type f32_r --transA T --transB N \
                    -m $size -n $size -k $size --rotating 512 \
                    --iters 20000 --cold_iters 200 --use_gpu_timer || exit 1
            done
        ) >"$OUT/hipblaslt_gpu$g.log" 2>&1 &
        pids+=($!)
    done
    for p in "${pids[@]}"; do wait "$p" || rc=1; done
    echo "--- TFLOPS per GPU (last run; hipblaslt-bench prints GFLOPS):"
    for ((g = 0; g < NGPUS; g++)); do
        line=$(grep -E '^[[:space:]]*[NT],[NT],' "$OUT/hipblaslt_gpu$g.log" | tail -1)
        gflops=$(awk -F, '{print $(NF-2)}' <<<"$line")
        printf '  GPU %d: %s\n' "$g" "${gflops:+$(awk -v x="$gflops" 'BEGIN{printf "%.0f TFLOPS", x/1000}')}"
        if [[ -z $line ]]; then tail -3 "$OUT/hipblaslt_gpu$g.log" | sed 's/^/    /'; fi
    done
    return 0
}

case $BENCH in
    rvs)       run_rvs || rc=1 ;;
    hipblaslt) run_hipblaslt || rc=1 ;;
    *)         echo "ERROR: BENCH must be auto, rvs or hipblaslt"; exit 2 ;;
esac

section "done (exit $rc); logs in $OUT"
echo "GPU usage of this job: jobstats $SLURM_JOB_ID"
exit $rc
