#!/usr/bin/env bash
# Regenerate backend/requirements.txt (hash-locked) from backend/requirements.in.
#
# Runs pip-compile INSIDE a linux python:3.12-slim container so the lock is
# resolved for the platform the backend image actually runs on (never on a
# macOS host — markers and wheel sets differ). The repo is mounted read-write
# only so the lock file can be written back.
#
# pip-compile keeps existing pins that still satisfy requirements.in (no
# --upgrade), so re-running on an unchanged requirements.in is a no-op — CI
# relies on that to detect a requirements.in edit without a re-lock.
#
# Usage: ./scripts/lock-requirements.sh            # re-lock, keep existing pins
#        ./scripts/lock-requirements.sh --upgrade  # bump everything allowed by .in
#        ./scripts/lock-requirements.sh --upgrade-package torch
#
# torch comes from the PyTorch CPU index (see the --extra-index-url in
# requirements.in); the emitted lock carries that index line so a plain
# `pip install --require-hashes -r requirements.txt` resolves torch==X+cpu.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"

PYTHON_IMAGE="${LOCK_PYTHON_IMAGE:-python:3.12-slim}"
PIP_VERSION="${LOCK_PIP_VERSION:-26.3}"
PIP_TOOLS_VERSION="${LOCK_PIP_TOOLS_VERSION:-7.7.0}"

docker run --rm \
  -v "$PROJECT_ROOT/backend:/src/backend" \
  -w /src \
  -e PIP_DISABLE_PIP_VERSION_CHECK=1 \
  -e HOST_UID="$(id -u)" \
  -e HOST_GID="$(id -g)" \
  -e PIP_VERSION="$PIP_VERSION" \
  -e PIP_TOOLS_VERSION="$PIP_TOOLS_VERSION" \
  "$PYTHON_IMAGE" \
  bash -euo pipefail -c '
    pip install --quiet --no-cache-dir "pip==$PIP_VERSION" "pip-tools==$PIP_TOOLS_VERSION"
    pip-compile --quiet --allow-unsafe --generate-hashes \
      --output-file=backend/requirements.txt backend/requirements.in "$@"
    chown "$HOST_UID:$HOST_GID" backend/requirements.txt
  ' lock "$@"

# CPU-only guard: the whole point of the CPU index is to keep CUDA out.
if grep -qiE '^(nvidia-|triton==|cuda-)' "$PROJECT_ROOT/backend/requirements.txt"; then
  echo "ERROR: lock contains CUDA/nvidia/triton packages — torch is not resolving from the CPU index" >&2
  exit 1
fi
echo "done — backend/requirements.txt regenerated"
