#!/usr/bin/env bash
set -euo pipefail

export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MAAPETIT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
export MAAPETIT_ROOT

if [ "$#" -eq 0 ]; then
  ARGS=(qq serve)
else
  ARGS=(qq "$@")
fi

if [ -x "${MAAPETIT_ROOT}/python/bin/python3" ]; then
  export PYTHONPATH="${MAAPETIT_ROOT}/src${PYTHONPATH:+:${PYTHONPATH}}"
  exec "${MAAPETIT_ROOT}/python/bin/python3" -u -m maapetit.cli "${ARGS[@]}"
fi

if [ -x "${MAAPETIT_ROOT}/.venv/bin/python" ]; then
  export PYTHONPATH="${MAAPETIT_ROOT}/src${PYTHONPATH:+:${PYTHONPATH}}"
  exec "${MAAPETIT_ROOT}/.venv/bin/python" -u -m maapetit.cli "${ARGS[@]}"
fi

export PYTHONPATH="${MAAPETIT_ROOT}/src${PYTHONPATH:+:${PYTHONPATH}}"
exec python3 -u -m maapetit.cli "${ARGS[@]}"
