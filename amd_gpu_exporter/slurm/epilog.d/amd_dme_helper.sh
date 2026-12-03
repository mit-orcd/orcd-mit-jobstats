#!/bin/bash
# Remove the job of each GPU for the AMD Device Metrics Exporter again (see
# prolog.d/amd_dme_helper.sh).
[ -d /var/run/exporter ] || exit 0
for s in /usr/local/etc/metrics/slurm/slurm-epilog.sh /db/amd-device-metrics/slurm-epilog.sh; do
  if [ -x "$s" ]; then
    "$s"
    break
  fi
done
exit 0
