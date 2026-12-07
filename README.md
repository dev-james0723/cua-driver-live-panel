# Cua Driver Live Panel (macOS 120Hz Background Monitor + Takeover Skill)

An open-source macOS **Agent Skill + 120Hz Hardware-Accelerated Live Panel** for [Cua Driver](https://cua.ai/) MCP computer use across **Google Antigravity**, **Claude Code**, **Codex**, **Cursor**, and **Grok CLI**.

Watch your AI agent operate native macOS apps and off-screen browser sessions **live inside your IDE's Browser Panel (`http://127.0.0.1:47590`)** without stealing your foreground focus or physical mouse cursor — and click **Take Over** / **Return to Agent** anytime to step in (e.g., for login, MFA, or CAPTCHA) with automatic action recording and sanitized handoff back to the agent.

---

## Features

- **120Hz Hardware H.264 Streaming (Zero External Dependencies)**
  - Native Swift engine (`engine/StreamEngine.swift`) captures any background or occluded macOS window via **Apple ScreenCaptureKit (`SCStream`)**, encodes directly on Apple Silicon Media Engine via **VideoToolbox Hardware H.264** (zero B-frames, real-time low latency), streams over pure-stdlib **RFC 6455 Binary WebSocket**, and decodes in hardware via browser **WebCodecs `VideoDecoder` → `<canvas>`**.
  - Dynamic window-resize adaptation (`SCStream.updateConfiguration`) and **idle auto-pause** (drops to ~0% CPU/GPU 6 seconds after no viewer tab is connected, resumes instantaneously on reconnect).
- **Visual Window Switcher (`Cmd+K`) with Live GPU Thumbnails**
  - Switch to any open macOS window or `ego-browser` TaskSpace visually with live `SCScreenshotManager` thumbnails.
  - **3 View Modes** (`1` **Carousel**, `2` **Gallery**, `3` **List** with large preview) + instant **`← → ↑ ↓` + `Enter`** keyboard navigation and `/` search filter.
- **Reliable Universal Background Control (`Mode: BG` & `Mode: Full`)**
  - **`Mode: BG` (default — zero focus steal)**:
    - Exact per-window Accessibility resolution (`_AXUIElementGetWindow`) with geometric smallest-area hit-testing — works even when the target window is completely buried behind your IDE and never hits sibling windows.
    - Automatic `AXManualAccessibility` activation for Electron / Chromium apps.
    - Full macOS AX interaction ladder: `AXPress` (buttons/links/Electron), `AXSelectedRows` (Finder/Xcode sidebars), `AXSelectedChildren` + `AXOpen` (Finder files & double-click folder open), 3-tier scrolling (`AXScrollBar` -> `AXScrollToVisible` -> `CGEvent`), and background `AXSelectedText`/`AXValue` typing.
    - Direct CDP input + native CSS cursor mirroring for off-screen `ego-browser` sessions.
  - **`Mode: Full` (explicit opt-in)**: Brief cursor-preserving HID dispatch for non-AX GPU/WebGL canvases (e.g., Maps, Figma, custom games) when you manually take over.
- **Silky Cursor-Anchored Zoom & Pan**
  - Continuous exponential trackpad pinch / `Cmd+Scroll` zoom anchored directly under your pointer, plus adjustable **Zoom Sensitivity (`⚙`, `0.2× – 2.5×`, Gentle / Normal / Fast)** persisted in `localStorage`. Control coordinates stay 100% pixel-accurate at any zoom level or panel size.
- **Human-in-the-Loop Take Over -> Action Recorder -> Return to Agent**
  - Click **Take Over** (or interact directly) to record your clicks, scrolls, navigation, and edits — **passwords, OTPs, and sensitive inputs are automatically redacted (`[redacted]`)**.
  - Click **Return to Agent** to generate a before/after state diff + action summary and immediately wake any waiting agent via `cua-live-viewer wait-handoff --prompt-only` (or copy the handoff prompt to clipboard when idle).

---

## Architecture

```text
macOS App Window (background / buried / virtual display)
  │  Apple ScreenCaptureKit (SCStream, up to 120Hz)
  ▼
engine/StreamEngine.swift  (compiled native Swift binary, ~200 KB)
  ├─ VideoToolbox Hardware H.264 (RealTime, zero B-frames) ──┐
  ├─ SCScreenshotManager GPU Thumbnails (2s cached actor)   ├──► Binary stdio ──► engine/server.py
  └─ Per-Window AX + CGEvent Input Engine (<1ms)            ◄──  JSON cmds    ◄──  (Pure Python stdlib)
                                                                                       │
                                                                      RFC 6455 Binary WebSocket
                                                                     http://127.0.0.1:47590/ws
                                                                                       │
                                                                                       ▼
                                                                 IDE Browser Panel (Antigravity / Cursor / Browser)
                                                                 WebCodecs VideoDecoder -> <canvas> (120Hz)
                                                                 + Visual Switcher (Cmd+K) + Zoom + Take Over
```

---

## Quick Start (macOS 14+)

### 1. Clone and install (engine + CLI + skill + Cua Driver MCP)

```bash
git clone https://github.com/dev-james0723/cua-driver-live-panel.git
cd cua-driver-live-panel

# Install engine, CLI (~/.local/bin/cua-live-viewer), skill, Cua Driver, and wire MCP servers:
./install.sh --with-cua
```

*(Already have `cua-driver` installed? Run `./install.sh --setup-mcp`, or `./install.sh` to install only the live viewer + skill.)*

### 2. Grant macOS permissions (one-time)

```bash
cua-driver permissions grant
```

Enable **CuaDriver** (and your terminal/IDE host if launching the viewer directly) under:
- **System Settings -> Privacy & Security -> Accessibility**
- **System Settings -> Privacy & Security -> Screen & System Audio Recording**

### 3. Start streaming any background window

```bash
# Watch any native macOS app window by PID + Window ID:
cua-live-viewer watch --pid <PID> --window-id <WID> --app "Finder"

# Or watch an off-screen ego-browser TaskSpace via CDP:
cua-live-viewer watch-ego --space <SPACE_ID> --page p1 --app "Browser"
```

Open **`http://127.0.0.1:47590`** inside your coding platform's Browser Panel (Antigravity, Cursor, VS Code Simple Browser, or any Chromium browser).

---

## Setting Up Cua Driver MCP Across Coding Agents

`./scripts/setup-mcp.sh` configures all installed agents automatically, or you can configure them manually:

- **Antigravity (`agy` / Desktop)**:
  ```bash
  agy mcp add cua-driver "$(command -v cua-driver)" mcp
  agy mcp list
  ```
  Optional: allow `mcp(cua-driver/*)` in `~/.gemini/antigravity-cli/settings.json`.
- **Claude Code / Codex / Cursor**:
  ```bash
  cua-driver connect --client claude --client codex --client cursor
  ```
- **Grok CLI**:
  ```bash
  grok mcp add cua-driver -- "$(command -v cua-driver)" mcp
  ```

### Optional Global Rule Snippet (Auto-Open Live Panel on Every Desktop Task)

Add this to your agent's global instructions (`~/.gemini/config/AGENTS.md`, `~/.codex/AGENTS.md`, `~/.claude/CLAUDE.md`, or `~/.grok/AGENTS.md`):

> Prefer the local `cua-driver` MCP server for local macOS desktop app control in background mode (`delivery_mode: "background"`). Whenever controlling a native macOS app via `cua-driver`, attach `~/.local/bin/cua-live-viewer watch --pid <PID> --window-id <WID> --app "<App>"` and open `http://127.0.0.1:47590` in the coding platform's Browser Panel. When blocked by login/MFA/CAPTCHA, ask the user to click **Take Over** and **Return to Agent**, then run `~/.local/bin/cua-live-viewer wait-handoff --prompt-only` to resume automatically.

---

## Keyboard Shortcuts Inside the Live Panel

| Shortcut | Action |
| --- | --- |
| `Cmd+K` | Open / close Visual Window Switcher |
| `1` / `2` / `3` *(in switcher)* | Switch between **Carousel**, **Gallery**, and **List** views |
| `←` `→` `↑` `↓` + `Enter` *(in switcher)* | Navigate thumbnails and switch window |
| `/` *(in switcher)* | Filter windows by app or title |
| Trackpad Pinch / `Cmd+Scroll` | Smooth cursor-anchored zoom (tune sensitivity via `⚙`) |
| `Cmd++` / `Cmd+-` / `Cmd+0` | Zoom in / Zoom out / Reset to Fit |
| `Option+Space + Drag` or Middle-Drag | Pan zoomed viewport |

---

## CLI Reference

```bash
cua-live-viewer watch --pid <PID> --window-id <WID> --app "<Name>"
cua-live-viewer watch-ego --space <ID> --page p1 --app "<Title>"
cua-live-viewer wait-handoff --prompt-only --timeout 600
cua-live-viewer handoff --prompt-only
cua-live-viewer status
cua-live-viewer stop
```

---

## Security & Privacy

- **Localhost-only**: Binds strictly to `127.0.0.1:47590` (never listens on `0.0.0.0`).
- **Secret redaction**: During **Take Over**, typing into `type="password"`, OTP, CVV, token, or native app fields never records raw characters in the handoff log.
- **No external runtime dependencies**: Uses only Apple system frameworks (`ScreenCaptureKit`, `VideoToolbox`, `ApplicationServices`, `AppKit`) and Python 3 standard library.

---

## Verification / Smoke Test

```bash
./scripts/smoke-test.sh
```

Compiles `StreamEngine.swift` with Swift 6, checks Python & shell syntax, and validates the binary protocol handshake + live macOS window enumeration.

## License

[MIT](LICENSE)
