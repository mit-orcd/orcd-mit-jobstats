#!/bin/bash
# Record the job of each GPU for the AMD Device Metrics Exporter, so that its
# hardware counter metrics carry the job in the label job_id. Runs AMD's own
# Slurm script, and only on nodes where that exporter is set up
# (/var/run/exporter exists), so it can sit in the prolog.d shared by all nodes.
[ -d /var/run/exporter ] || exit 0
for s in /usr/local/etc/metrics/slurm/slurm-prolog.sh /db/amd-device-metrics/slurm-prolog.sh; do
  if [ -x "$s" ]; then
    "$s"
    break
  fi
done
exit 0
