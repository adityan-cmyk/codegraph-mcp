#!/usr/bin/env bash
# Generate a SCIP index of the codebase with rust-analyzer.
#
# SCIP (Source Code Intelligence Protocol) gives precise, type-resolved
# symbol definitions + references — vs the regex extractor's approximate
# edges. Runs in a one-off container (rust image), clones the repo to a
# writable location (the live mount is read-only), indexes, and writes the
# protobuf dump for the Python ingestor.
#
# Usage: bash scripts/generate-scip.sh [repo-rev]     (default: current HEAD)
# Output: scip-data/index.scip
#
# rust-analyzer comes from `rustup component add` for the repo's pinned
# toolchain — rustup checks the component's sha256 against the channel
# manifest, so no unverified binary is downloaded. The scip-cache volume keeps
# the cargo registry between runs.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
OUT_DIR="$PROJECT_ROOT/scip-data"
mkdir -p "$OUT_DIR"

. "$SCRIPT_DIR/common.sh"
: "${CODEBASE_REPO_PATH:=$(env_get CODEBASE_REPO_PATH "$PROJECT_ROOT/.env")}"

REPO_HOST_PATH="${CODEBASE_REPO_PATH:?set CODEBASE_REPO_PATH in .env}"
REV="${1:-}"
# Pinned image (not the floating rust:1-bookworm) so rustup/cargo/git in the
# container don't change under us. Override with RUST_IMAGE=rust:<ver>-bookworm.
RUST_IMAGE="${RUST_IMAGE:-rust:1.100.1-bookworm}"

docker run --rm \
  -v "$REPO_HOST_PATH:/source:ro" \
  -v "$OUT_DIR:/out" \
  -v scip_cache:/cache \
  -e CARGO_HOME=/cache/cargo \
  -e REV="$REV" \
  -w /work \
  "$RUST_IMAGE" \
  bash -euo pipefail -c '
    set -x

    # local clone (no network needed for the clone itself)
    git config --global --add safe.directory "*"
    git clone --quiet /source /work/repo
    cd /work/repo
    if [ -n "$REV" ]; then
      git checkout --quiet --detach "$(git rev-parse --verify --end-of-options "$REV^{commit}")"
    fi
    git rev-parse HEAD > /out/source-rev.txt

    # rust-analyzer for the toolchain this checkout pins (rust-toolchain.toml);
    # rustup verifies the download against the channel manifest checksum
    for attempt in 1 2 3 4 5; do
      if rustup component add rust-analyzer; then break; fi
      echo "rust-analyzer install failed (attempt $attempt/5), retrying in 20s" >&2
      sleep 20
    done
    RA="$(rustup which rust-analyzer)"

    # dependency resolution — cached registry makes re-runs fast
    for attempt in 1 2 3 4 5; do
      if cargo fetch --quiet; then break; fi
      echo "cargo fetch failed (attempt $attempt/5), retrying in 30s" >&2
      sleep 30
    done

    # NOTE: rust-analyzer scip writes to a FILE (--output), not stdout
    "$RA" scip . --output /out/index.scip 2> /out/scip-stderr.log
    test -s /out/index.scip
    ls -la /out/index.scip
    echo "SCIP index generated at revision $(cat /out/source-rev.txt)"
  '

echo "done — $OUT_DIR/index.scip"
