#!/usr/bin/env bash
# Prepare the backend-only development container after Docker-in-Docker starts.
set -euo pipefail

WORKSPACE_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PATH="$HOME/.local/bin:$PATH"
export ZEROPOINT_ROOT_PATH="${ZEROPOINT_ROOT_PATH:-$WORKSPACE_ROOT}"
export ZP_MODULE_STORAGE="${ZP_MODULE_STORAGE:-$WORKSPACE_ROOT/data/modules}"
export ZEROPOINT_AGENT_LOCAL=1

if [ ! -f "$ZEROPOINT_ROOT_PATH/data/state.db" ]; then
    python "$WORKSPACE_ROOT/scripts/defaults.py"
fi

echo "ZeroPoint development state is ready."
