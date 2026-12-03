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
# Multi-repo (CODEGRAPH_REPOS set in .env): one Rust index per repo whose
# "languages" is unset or includes rust/auto, written to
# scip-data/<scip_dir below /scip-data>/index-rust.scip (default
# scip-data/<name>/) — set each repo's "scip_dir" to the matching container
# path (/scip-data/<name>). [repo-rev] then applies to every repo; set
# SCIP_REPO=<name> to index one repo only. Other languages: docs/languages.md.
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
: "${CODEGRAPH_REPOS:=$(env_get CODEGRAPH_REPOS "$PROJECT_ROOT/.env")}"
: "${CODEBASE_REPOS_DIR:=$(env_get CODEBASE_REPOS_DIR "$PROJECT_ROOT/.env")}"

REV="${1:-}"
# Pinned image (not the floating rust:1-bookworm) so rustup/cargo/git in the
# container don't change under us. Override with RUST_IMAGE=rust:<ver>-bookworm.
RUST_IMAGE="${RUST_IMAGE:-rust:1.100.1-bookworm}"

# generate_rust_scip HOST_REPO_PATH OUT_DIR OUT_FILE
generate_rust_scip() {
local REPO_HOST_PATH="$1" OUT_DIR="$2" OUT_FILE="$3"
mkdir -p "$OUT_DIR"
docker run --rm \
  -v "$REPO_HOST_PATH:/source:ro" \
  -v "$OUT_DIR:/out" \
  -v scip_cache:/cache \
  -e CARGO_HOME=/cache/cargo \
  -e REV="$REV" \
  -e OUT_FILE="$OUT_FILE" \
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
    "$RA" scip . --output "/out/$OUT_FILE" 2> /out/scip-stderr.log
    test -s "/out/$OUT_FILE"
    ls -la "/out/$OUT_FILE"
    echo "SCIP index generated at revision $(cat /out/source-rev.txt)"
  ' </dev/null  # never consume the repo list the caller loop reads
echo "done — $OUT_DIR/$OUT_FILE"
}

if [[ -z "${CODEGRAPH_REPOS:-}" ]]; then
  generate_rust_scip "${CODEBASE_REPO_PATH:?set CODEBASE_REPO_PATH in .env}" "$OUT_DIR" index.scip
  exit 0
fi

REPOS_TSV=$(codegraph_repos_tsv "$CODEGRAPH_REPOS")
generated=0
while IFS=$'\t' read -r r_name r_path _r_branch r_langs r_scip; do
  [[ -n "$r_name" ]] || continue
  if [[ -n "${SCIP_REPO:-}" && "$r_name" != "$SCIP_REPO" ]]; then
    continue
  fi
  case ",${r_langs// /}," in
    ,,|*,rust,*|*,rs,*|*,auto,*) ;;
    *) echo "skip $r_name: languages=$r_langs has no rust (see docs/languages.md for other indexers)"; continue ;;
  esac
  host_path=$(repo_host_path "$r_path") || exit 1
  sub="$r_name"
  if [[ -n "$r_scip" ]]; then
    case "$r_scip" in
      *..*) echo "scip_dir $r_scip must not contain '..'" >&2; exit 1 ;;
      /scip-data/*) sub="${r_scip#/scip-data/}" ;;
      *) echo "skip $r_name: scip_dir $r_scip is not under /scip-data (the compose mount)" >&2; continue ;;
    esac
  fi
  echo "== $r_name ($host_path) -> scip-data/$sub/index-rust.scip"
  generate_rust_scip "$host_path" "$OUT_DIR/$sub" index-rust.scip
  generated=$((generated + 1))
done <<< "$REPOS_TSV"
echo "generated $generated per-repo index(es)"
