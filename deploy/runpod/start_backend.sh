#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd -- "${SCRIPT_DIR}/../.." && pwd)"

cd "${PROJECT_ROOT}"
export HOST="${HOST:-0.0.0.0}"
export PORT="${PORT:-8000}"
export GEOPULSE_BACKEND_API_ONLY=1
export GEOPULSE_ADMIN_AUTH_REQUIRED=1

exec python -u admin_server.py
