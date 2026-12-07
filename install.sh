#!/usr/bin/env bash
set -euo pipefail

# One-command installer for cua-driver-live-panel (macOS 14+)
#
# Usage:
#   ./install.sh                  # Install engine, CLI, and skill into detected agents
#   ./install.sh --setup-mcp      # Also install/connect cua-driver MCP across agents
#   ./install.sh --with-cua       # Install cua-driver first if missing, then connect MCP

if [ "$(uname -s)" != "Darwin" ]; then
  echo "Error: cua-driver-live-panel requires macOS 14+ (ScreenCaptureKit + VideoToolbox)." >&2
  exit 1
fi

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="$HOME/.local/share/cua-live-viewer"
BIN_DIR="$HOME/.local/bin"
SKILL_SRC="$REPO_DIR/skills/cua-live-panel"
SKILL_DEST="$INSTALL_DIR/skill"

SETUP_MCP=0
INSTALL_CUA=0
for arg in "$@"; do
  case "$arg" in
    --setup-mcp) SETUP_MCP=1 ;;
    --with-cua) INSTALL_CUA=1; SETUP_MCP=1 ;;
    -h|--help)
      echo "Usage: ./install.sh [--setup-mcp] [--with-cua]"
      exit 0
      ;;
  esac
done

if ! command -v swiftc >/dev/null 2>&1; then
  echo "Error: swiftc not found. Run: xcode-select --install" >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "Error: python3 not found." >&2
  exit 1
fi

if [ "$INSTALL_CUA" -eq 1 ] && ! command -v cua-driver >/dev/null 2>&1 && [ ! -x "$HOME/.local/bin/cua-driver" ]; then
  echo "==> Installing Cua Driver..."
  /bin/bash -c "$(curl -fsSL https://cua.ai/driver/install.sh)"
fi

echo "==> Installing engine to $INSTALL_DIR..."
mkdir -p "$INSTALL_DIR" "$BIN_DIR" "$SKILL_DEST"
cp "$REPO_DIR/engine/StreamEngine.swift" "$INSTALL_DIR/StreamEngine.swift"
cp "$REPO_DIR/engine/server.py" "$INSTALL_DIR/server.py"
cp "$SKILL_SRC/SKILL.md" "$SKILL_DEST/SKILL.md"
chmod +x "$INSTALL_DIR/server.py"

echo "==> Compiling native Swift 120Hz ScreenCaptureKit + VideoToolbox engine..."
swiftc -O "$INSTALL_DIR/StreamEngine.swift" \
  -framework AppKit \
  -framework ApplicationServices \
  -framework CoreGraphics \
  -framework CoreMedia \
  -framework CoreVideo \
  -framework ScreenCaptureKit \
  -framework VideoToolbox \
  -o "$INSTALL_DIR/cua-stream-engine.tmp"
chmod +x "$INSTALL_DIR/cua-stream-engine.tmp"
mv -f "$INSTALL_DIR/cua-stream-engine.tmp" "$INSTALL_DIR/cua-stream-engine"

ln -sfn "$INSTALL_DIR/server.py" "$BIN_DIR/cua-live-viewer"
echo "    Installed CLI: $BIN_DIR/cua-live-viewer"

echo "==> Linking cua-live-panel skill into detected agent directories..."
SKILL_DIRS=(
  "$HOME/.agents/skills"
  "$HOME/.claude/skills"
  "$HOME/.gemini/config/skills"
  "$HOME/.grok/skills"
)
for dir in "${SKILL_DIRS[@]}"; do
  if [ -d "$dir" ]; then
    ln -sfn "$SKILL_DEST" "$dir/cua-live-panel"
    echo "    Linked: $dir/cua-live-panel"
  fi
done

if [ "$SETUP_MCP" -eq 1 ]; then
  echo "==> Configuring Cua Driver MCP servers..."
  bash "$REPO_DIR/scripts/setup-mcp.sh"
fi

echo ""
echo "Done! Quick start:"
echo "  1. Ensure macOS Accessibility + Screen Recording permissions are granted:"
echo "       cua-driver permissions grant"
echo "  2. Attach any background macOS window to the live 120Hz panel:"
echo "       cua-live-viewer watch --pid <PID> --window-id <WID> --app \"Finder\""
echo "  3. Open http://127.0.0.1:47590 in Antigravity / Cursor / browser."
echo "     Press Cmd+K inside the panel to switch windows (Carousel / Gallery / List)."
