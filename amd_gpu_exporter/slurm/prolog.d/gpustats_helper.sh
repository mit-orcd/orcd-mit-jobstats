#!/bin/bash
# Record the job of each GPU for the GPU exporters (NVIDIA:
# nvidia_gpu_prometheus_exporter, AMD: amd_gpu_exporter.py):
# /run/gpustat/<GPU index> (and /run/gpustat/<UUID> on NVIDIA) holds
# "<jobid> <uid>".
#
# Same as slurm/prolog.d/gpustats_helper.sh of upstream jobstats, but also
# works on AMD nodes: the GPU index is also taken from SLURM_JOB_GPUS and
# ROCR_VISIBLE_DEVICES, and nvidia-smi is only called where it exists.
DEST=/run/gpustat
[ -e $DEST ] || mkdir -m 755 $DEST
declare -A seen
for i in ${SLURM_JOB_GPUS//,/ } ${GPU_DEVICE_ORDINAL//,/ } ${CUDA_VISIBLE_DEVICES//,/ } \
         ${ROCR_VISIBLE_DEVICES//,/ }; do
  [ -n "${seen[$i]}" ] && continue
  seen[$i]=1
  echo $SLURM_JOB_ID $SLURM_JOB_UID > $DEST/$i
  if [ "${i:0:3}" != "MIG" ] && [ -x /usr/bin/nvidia-smi ]; then
    UUID="`/usr/bin/nvidia-smi --query-gpu=uuid --format=noheader,csv -i $i`"
    [ -n "$UUID" ] && echo $SLURM_JOB_ID $SLURM_JOB_UID > "$DEST/$UUID"
  fi
done
exit 0
