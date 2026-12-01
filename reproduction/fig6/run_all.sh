#!/usr/bin/env bash
set -euo pipefail
export SHELL=/bin/bash
python3 -u /work/fig6_experiment/run_fig6_mininet.py \
  --protocols quack,pep,quic,tcp \
  --trials 10 \
  --cubic-rollback off \
  --output /work/fig6_experiment/main_10trials \
  --resume
python3 -u /work/fig6_experiment/run_fig6_mininet.py \
  --protocols quic,quack \
  --losses 1.0,4.0 \
  --trials 3 \
  --cubic-rollback on \
  --output /work/fig6_experiment/sensitivity_rollback \
  --resume
