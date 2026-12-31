#!/usr/bin/env sh
set -eu

usage() {
  echo "usage: sh scripts/check.sh [all|lint|test|artifacts [--cached|--tracked]]" >&2
}

check_artifacts() {
  mode="${1:-}"
  if [ -z "$mode" ]; then
    mode="--tracked"
  fi
  case "$mode" in
    --cached) paths=$(git diff --cached --name-only --diff-filter=ACM) ;;
    --tracked) paths=$(git ls-files) ;;
    *)
      usage
      exit 2
      ;;
  esac
  forbidden=$(printf '%s\n' "$paths" | grep -E '(\.wav$|\.als$|\.logicx/| Project/| Logic Project/)' || true)
  if [ -n "$forbidden" ]; then
    echo "Error: Forbidden audio or generated DAW project files:" >&2
    echo "$forbidden" >&2
    exit 1
  fi
}

case "${1:-all}" in
  all)
    check_artifacts --tracked
    uv run --no-sync ruff check . --output-format=concise
    uv run --no-sync python3 -m unittest discover -s tests
    ;;
  lint)
    uv run --no-sync ruff check . --output-format=concise
    ;;
  test)
    uv run --no-sync python3 -m unittest discover -s tests
    ;;
  artifacts)
    check_artifacts "${2:-}"
    ;;
  *)
    usage
    exit 2
    ;;
esac
