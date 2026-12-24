#!/bin/bash
set -euo pipefail
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_DIR"
set -a
source "$REPO_DIR/.env"
set +a
export PYTHONUNBUFFERED=1
exec "$REPO_DIR/.venv/bin/douban-weread-feishu"
