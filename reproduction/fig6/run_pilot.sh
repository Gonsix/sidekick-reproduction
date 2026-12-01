#!/usr/bin/env bash
set -euo pipefail
export SHELL=/bin/bash
python3 -u /work/fig6_experiment/run_fig6_mininet.py \
  --protocols quack,pep,tcp \
  --losses 0,1.0,3.0,5.0,8.0 \
  --trials 2 \
  --cubic-rollback off \
  --output /work/fig6_experiment/pilot \
  --resume
python3 -u /work/fig6_experiment/run_fig6_mininet.py \
  --protocols quic \
  --losses 0,1.0,3.0,5.0 \
  --trials 2 \
  --cubic-rollback off \
  --output /work/fig6_experiment/pilot \
  --resume
