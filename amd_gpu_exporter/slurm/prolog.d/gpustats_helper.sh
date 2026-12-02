#!/bin/bash
# Record the job of each GPU for the GPU exporters (NVIDIA:
# nvidia_gpu_prometheus_exporter, AMD: amd_gpu_exporter.py):
# /run/gpustat/<GPU index> (and /run/gpustat/<UUID> on NVIDIA) holds
# "<jobid> <uid>".
#
# Same as slurm/prolog.d/gpustats_helper.sh of upstream jobstats, but also
# works on AMD nodes: the GPU index is also taken from SLURM_JOB_GPUS and
# ROCR_VISIBLE_DEVICES, and the nvidia-smi output is only used if it is a
# GPU UUID (nvidia-smi may be installed on a node without an NVIDIA driver,
# and then prints an error message instead).
DEST=/run/gpustat
[ -e $DEST ] || mkdir -m 755 $DEST
declare -A seen
for i in ${SLURM_JOB_GPUS//,/ } ${GPU_DEVICE_ORDINAL//,/ } ${CUDA_VISIBLE_DEVICES//,/ } \
         ${ROCR_VISIBLE_DEVICES//,/ }; do
  [ -n "${seen[$i]}" ] && continue
  seen[$i]=1
  echo $SLURM_JOB_ID $SLURM_JOB_UID > $DEST/$i
  if [ "${i:0:3}" != "MIG" ] && [ -x /usr/bin/nvidia-smi ]; then
    UUID="`/usr/bin/nvidia-smi --query-gpu=uuid --format=noheader,csv -i $i 2>/dev/null`"
    case "$UUID" in
      GPU-*) echo $SLURM_JOB_ID $SLURM_JOB_UID > "$DEST/$UUID" ;;
    esac
  fi
done
exit 0
