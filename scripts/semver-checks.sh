#!/usr/bin/env bash
# cargo-semver-checks — detect breaking public-API changes between two
# revisions of the codebase. Runs in a one-off container against a local
# clone (the live mount is read-only).
#
# Usage: bash scripts/semver-checks.sh [baseline-rev] [head-rev]
#   baseline: defaults to HEAD~30 (tunable)
#   head:     defaults to HEAD
#
# Only rust semver — workspace crates with public APIs are checked.
#
# cargo-semver-checks is built with `cargo install --locked` from crates.io
# (source checksums verified against the registry index) — no prebuilt binary
# is downloaded. Pin it with SEMVER_CHECKS_VERSION=x.y.z; it must support the
# rustdoc JSON format of the stable toolchain used below. The semver-cache
# volume keeps the build between runs.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"

. "$SCRIPT_DIR/common.sh"
: "${CODEBASE_REPO_PATH:=$(env_get CODEBASE_REPO_PATH "$PROJECT_ROOT/.env")}"
SEMVER_CHECKS_VERSION="${SEMVER_CHECKS_VERSION:-}"

REPO_HOST_PATH="${CODEBASE_REPO_PATH:?set CODEBASE_REPO_PATH in .env}"
BASELINE="${1:-HEAD~30}"
HEAD_REV="${2:-HEAD}"

echo "semver-checks: baseline=$BASELINE head=$HEAD_REV"

docker run --rm \
  -v "$REPO_HOST_PATH:/source:ro" \
  -v "$PROJECT_ROOT/logs:/out" \
  -v semver_cache:/cache \
  -e CARGO_INSTALL_ROOT=/cache/install \
  -e BASELINE="$BASELINE" \
  -e HEAD_REV="$HEAD_REV" \
  -e SEMVER_CHECKS_VERSION="$SEMVER_CHECKS_VERSION" \
  -w /work \
  rust:1-bookworm \
  bash -euo pipefail -c '
    set -x
    git config --global --add safe.directory "*"
    git clone --quiet /source /work/repo
    cd /work/repo

    # their deps can require a newer stable than the image ships
    # (aws-types needed 1.94.1 when the image had 1.94.0)
    for attempt in 1 2 3; do
      if rustup update stable 2>&1 | tail -1; then break; fi
      echo "rustup update failed (attempt $attempt/3)" >&2; sleep 20
    done
    rustup default stable
    # the repo pins 1.94.0 via rust-toolchain.toml but its current deps
    # need newer (aws-types requires 1.94.1+) — env override wins
    export RUSTUP_TOOLCHAIN=stable

    # checksum-verified source build (see header); cached in /cache/install/bin
    export PATH="/cache/install/bin:$PATH"
    for attempt in 1 2 3; do
      if cargo install --locked cargo-semver-checks ${SEMVER_CHECKS_VERSION:+--version "$SEMVER_CHECKS_VERSION"}; then break; fi
      echo "cargo-semver-checks install failed (attempt $attempt/3)" >&2; sleep 20
    done

    BASELINE_SHA="$(git rev-parse --verify --end-of-options "$BASELINE^{commit}")"
    git checkout --quiet --detach "$(git rev-parse --verify --end-of-options "$HEAD_REV^{commit}")"
    cargo semver-checks check-release --baseline-rev "$BASELINE_SHA" 2>&1 | tee /out/semver-report.txt
    echo "report saved to logs/semver-report.txt"
  '
