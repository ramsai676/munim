#!/usr/bin/env bash
# Runs the full eval suite in order. Results land in evals/results/.
set -e
export PYTHONIOENCODING=utf-8
python -m evals.run_eval --offline
python -m evals.run_eval
python -m evals.run_eval --chaos 0.3
