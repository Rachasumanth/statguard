#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
LOCAL_BIN="$HOME/.local/bin"
export PATH="$LOCAL_BIN:$PATH"

log() {
  printf '[setup] %s\n' "$*"
}

fail() {
  printf '[setup] ERROR: %s\n' "$*" >&2
  exit 1
}

require_cmd() {
  local cmd="$1"
  local hint="$2"
  command -v "$cmd" >/dev/null 2>&1 || fail "'$cmd' is required. $hint"
}

log "Verifying base tools (jq, rg, python3, uv, node, npm)..."
require_cmd jq "Install jq (e.g., apt/pacman/brew install jq)."
require_cmd rg "Install ripgrep (e.g., apt/pacman/brew install ripgrep)."
require_cmd python3 "Install Python >= 3.11."
require_cmd uv "Install uv (https://docs.astral.sh/uv/)."
require_cmd node "Install Node.js >= 20."
require_cmd npm "Install npm."

python3 -c 'import sys; assert sys.version_info >= (3, 11), f"Python >= 3.11 required, found {sys.version}"'

log "Checking Flagsmith CLI v2.0.0..."
CLI_OK=0
if command -v flagsmith >/dev/null 2>&1; then
  CLI_VER="$(flagsmith --version 2>/dev/null || true)"
  if printf '%s' "$CLI_VER" | grep -qE 'v?2\.'; then
    CLI_OK=1
    log "Flagsmith CLI already installed: $CLI_VER"
  else
    log "Found incompatible Flagsmith CLI ($CLI_VER); upgrading to v2.0.0..."
  fi
fi

if [ "$CLI_OK" -ne 1 ]; then
  mkdir -p "$LOCAL_BIN"
  if curl -fsSL https://get.flagsmith.com | sh -s -- --version v2.0.0 --no-modify-path --bin-dir "$LOCAL_BIN"; then
    log "Installed Flagsmith CLI v2.0.0 via get.flagsmith.com"
  else
    log "get.flagsmith.com failed; falling back to npm install -g @flagsmith/cli@2.0.0"
    npm install -g @flagsmith/cli@2.0.0
  fi
  CLI_VER="$(flagsmith --version 2>/dev/null || true)"
  printf '%s' "$CLI_VER" | grep -qE 'v?2\.' || fail "Flagsmith CLI v2+ verification failed (got: $CLI_VER)"
  log "Verified Flagsmith CLI: $CLI_VER"
fi

log "Checking skills-ref==0.1.1 (agentskills CLI)..."
if ! command -v agentskills >/dev/null 2>&1; then
  uv tool install skills-ref==0.1.1
fi

if [ -x "$LOCAL_BIN/agentskills" ] && ! command -v skills-ref >/dev/null 2>&1; then
  ln -sf "$LOCAL_BIN/agentskills" "$LOCAL_BIN/skills-ref"
  log "Created compatibility symlink: $LOCAL_BIN/skills-ref -> agentskills"
fi

if command -v agentskills >/dev/null 2>&1; then
  log "Verified agentskills: $(agentskills --version 2>&1 || true)"
else
  uvx --from skills-ref==0.1.1 agentskills --version >/dev/null
  log "Verified skills-ref==0.1.1 via uvx"
fi

log "Checking .env and .env.sandbox (never overwriting existing files)..."
if [ ! -f "$REPO_ROOT/.env" ]; then
  if [ -f "$REPO_ROOT/.env.example" ]; then
    cp "$REPO_ROOT/.env.example" "$REPO_ROOT/.env"
    chmod 600 "$REPO_ROOT/.env"
    log "Initialized .env from .env.example (edit with your Flagsmith keys for cloud mode)."
  else
    fail ".env.example not found at $REPO_ROOT/.env.example"
  fi
else
  log "Preserving existing .env (untouched)."
fi

if [ ! -f "$REPO_ROOT/.env.sandbox" ]; then
  if [ -f "$REPO_ROOT/.env.example" ]; then
    cp "$REPO_ROOT/.env.example" "$REPO_ROOT/.env.sandbox"
    chmod 600 "$REPO_ROOT/.env.sandbox"
    log "Initialized .env.sandbox from .env.example."
  fi
else
  log "Preserving existing .env.sandbox (untouched)."
fi

log "Installing module dependencies cleanly..."
if [ -f "$REPO_ROOT/sandbox/pyproject.toml" ]; then
  log "Syncing sandbox/..."
  PYTHONPATH="$REPO_ROOT" python3 -m sandbox.server --help >/dev/null
fi

if [ -f "$REPO_ROOT/app/package.json" ]; then
  log "Installing app/ npm dependencies..."
  (cd "$REPO_ROOT/app" && npm install --no-audit --no-fund)
fi

if [ -f "$REPO_ROOT/scripts/traffic/package.json" ]; then
  log "Installing scripts/traffic/ npm dependencies..."
  (cd "$REPO_ROOT/scripts/traffic" && npm install --no-audit --no-fund)
fi

if [ -f "$REPO_ROOT/agent/pyproject.toml" ]; then
  log "Syncing agent/ uv dependencies..."
  (cd "$REPO_ROOT/agent" && uv sync)
fi

if [ -f "$REPO_ROOT/tests/pyproject.toml" ]; then
  log "Syncing tests/ uv dependencies..."
  (cd "$REPO_ROOT/tests" && uv sync)
fi

log "Setup complete."
