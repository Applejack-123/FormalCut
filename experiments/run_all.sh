#!/usr/bin/env bash
# One-click E1-E4 runner for FormaCut experiments (Unix/macOS/Linux or Docker).
set -euo pipefail
cd "$(dirname "$0")/.."

if [ -z "${PYTHON_BIN:-}" ]; then
  if command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN=python3
  else
    PYTHON_BIN=python
  fi
fi
export PYTHONUTF8=1
exec "${PYTHON_BIN}" -B experiments/run_experiments.py "$@"
