#!/usr/bin/env bash
# Creates .venv + installs deps on first run, starts AETHER and opens the browser.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"

DEMO=0
PORT=8073

while [[ $# -gt 0 ]]; do
  case "$1" in
    --demo|-d)
      DEMO=1
      shift
      ;;
    --port|-p)
      if [[ $# -lt 2 ]]; then
        echo "Error: --port requires a value" >&2
        exit 1
      fi
      PORT="$2"
      shift 2
      ;;
    --help|-h)
      echo "Usage: ./run.sh [--demo] [--port <port>]"
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      echo "Usage: ./run.sh [--demo] [--port <port>]" >&2
      exit 1
      ;;
  esac
done

PYTHON_BIN="${PYTHON:-python3}"

if [[ ! -x .venv/bin/python ]]; then
  "$PYTHON_BIN" -m venv .venv
  if [[ "$(uname -s)" == "Darwin" ]]; then
    # nvidia-cublas-cu12 has no macOS wheels (CUDA is unavailable on macOS).
    grep -vE '^nvidia-cublas-cu12([=<>!~]|$)' requirements.txt | .venv/bin/python -m pip install -r /dev/stdin
  else
    .venv/bin/python -m pip install -r requirements.txt
  fi
fi

(
  sleep 2
  URL="http://127.0.0.1:${PORT}"
  if command -v open >/dev/null 2>&1; then
    open "$URL" >/dev/null 2>&1 || true
  elif command -v xdg-open >/dev/null 2>&1; then
    xdg-open "$URL" >/dev/null 2>&1 || true
  fi
) &

ARGS=(-m server --port "$PORT")
if [[ "$DEMO" -eq 1 ]]; then
  ARGS+=(--demo)
fi

exec .venv/bin/python "${ARGS[@]}"
