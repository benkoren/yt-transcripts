#!/usr/bin/env bash
# Rebuild Markdown transcripts from local raw captions (no network).
# Finds yt_transcripts.py next to this script and works from any cwd.
# Output and venv come from yt_transcripts.local.toml (created on first run).
# Prefers OUT/raw; accepts a leftover OUT/_raw from v8.4. Never renames either folder.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
PY_SCRIPT="$SCRIPT_DIR/yt_transcripts.py"

if [[ ! -f "$PY_SCRIPT" ]]; then
  echo "yt_transcripts.py not found next to $0 (looked in $SCRIPT_DIR)" >&2
  exit 1
fi

pick_python() {
  local local_toml="$SCRIPT_DIR/yt_transcripts.local.toml"
  local venv=""
  if [[ -f "$local_toml" ]]; then
    venv="$(sed -n 's/^venv[[:space:]]*=[[:space:]]*"\(.*\)"/\1/p' "$local_toml" | tail -n 1)"
  fi
  if [[ -n "${venv}" && -x "${venv}/bin/python" ]]; then
    printf '%s\n' "${venv}/bin/python"
    return 0
  fi
  if [[ -x "$HOME/.venvs/yt-transcripts/bin/python" ]]; then
    printf '%s\n' "$HOME/.venvs/yt-transcripts/bin/python"
    return 0
  fi
  if command -v python3 >/dev/null 2>&1; then
    command -v python3
    return 0
  fi
  echo "python3 not found. Install Python 3.10+ or create $HOME/.venvs/yt-transcripts." >&2
  exit 1
}

PY="$(pick_python)"
export YT_TRANSCRIPTS_WRAPPER=1
export YT_TRANSCRIPTS_SCRIPT_DIR="$SCRIPT_DIR"
exec "$PY" "$PY_SCRIPT" rebuild --timestamps "$@"
