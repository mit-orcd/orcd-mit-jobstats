#!/bin/bash
# Remove the GPU records of the job written by prolog.d/gpustats_helper.sh.
#
# Same as slurm/epilog.d/gpustats_helper.sh of upstream jobstats, but also
# works on AMD nodes (see the prolog).
DEST=/run/gpustat
[ -e $DEST ] || mkdir -m 755 $DEST
declare -A seen
for i in ${SLURM_JOB_GPUS//,/ } ${GPU_DEVICE_ORDINAL//,/ } ${CUDA_VISIBLE_DEVICES//,/ } \
         ${ROCR_VISIBLE_DEVICES//,/ }; do
  [ -n "${seen[$i]}" ] && continue
  seen[$i]=1
  rm -f $DEST/$i
  if [ "${i:0:3}" != "MIG" ] && [ -x /usr/bin/nvidia-smi ]; then
    UUID="`/usr/bin/nvidia-smi --query-gpu=uuid --format=noheader,csv -i $i 2>/dev/null`"
    case "$UUID" in
      GPU-*) rm -f "$DEST/$UUID" ;;
    esac
  fi
done
exit 0
