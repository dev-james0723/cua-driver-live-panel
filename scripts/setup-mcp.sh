#!/usr/bin/env bash
set -euo pipefail

# Setup Cua Driver as a local stdio MCP server across supported coding agents:
#   Antigravity (`agy`), Claude Code (`claude`), Codex (`codex`), Grok (`grok`), Cursor.

CUA_BIN="$(command -v cua-driver || echo "$HOME/.local/bin/cua-driver")"
if [ ! -x "$CUA_BIN" ]; then
  echo "cua-driver not found. Install it first:" >&2
  echo '  /bin/bash -c "$(curl -fsSL https://cua.ai/driver/install.sh)"' >&2
  exit 1
fi

echo "Using cua-driver: $CUA_BIN ($("$CUA_BIN" --version 2>/dev/null || echo 'installed'))"

# 1. Antigravity (agy CLI + Desktop shared ~/.gemini/config/mcp_config.json)
if command -v agy >/dev/null 2>&1; then
  echo "[Antigravity] Registering cua-driver MCP..."
  agy mcp add cua-driver "$CUA_BIN" mcp >/dev/null 2>&1 || true
  # Ensure agy CLI settings allow mcp(cua-driver/*) if settings.json exists
  AGY_SETTINGS="$HOME/.gemini/antigravity-cli/settings.json"
  if [ -f "$AGY_SETTINGS" ] && command -v python3 >/dev/null 2>&1; then
    python3 - "$AGY_SETTINGS" <<'PY'
import json, sys
path = sys.argv[1]
try:
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    perms = data.setdefault("permissions", {})
    allow = perms.setdefault("allow", [])
    if "mcp(cua-driver/*)" not in allow:
        allow.append("mcp(cua-driver/*)")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        print("[Antigravity] Added mcp(cua-driver/*) to antigravity-cli/settings.json")
except Exception as e:
    print(f"[Antigravity] Skipped settings.json update: {e}")
PY
  fi
  echo "[Antigravity] OK"
fi

# 2. Claude Code, Codex, Cursor via official cua-driver connect
CLIENTS=()
command -v claude >/dev/null 2>&1 && CLIENTS+=(--client claude)
command -v codex >/dev/null 2>&1 && CLIENTS+=(--client codex)
[ -d "$HOME/.cursor" ] && CLIENTS+=(--client cursor)

if [ "${#CLIENTS[@]}" -gt 0 ]; then
  echo "[Claude / Codex / Cursor] Connecting via cua-driver connect..."
  "$CUA_BIN" connect "${CLIENTS[@]}" || true
fi

# 3. Grok CLI
if command -v grok >/dev/null 2>&1; then
  echo "[Grok] Registering cua-driver MCP..."
  grok mcp add cua-driver -- "$CUA_BIN" mcp >/dev/null 2>&1 || true
  if [ -d "$HOME/.cua-driver/skills/cua-driver" ] && [ -d "$HOME/.grok/skills" ]; then
    ln -sfn "$HOME/.cua-driver/skills/cua-driver" "$HOME/.grok/skills/cua-driver"
  fi
  echo "[Grok] OK"
fi

echo "MCP setup complete. Restart or open a new agent session for tools to load."
