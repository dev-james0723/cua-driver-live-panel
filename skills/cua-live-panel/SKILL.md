---
name: cua-live-panel
description: >-
  Set up Cua Driver as a local MCP server and attach the 120Hz ScreenCaptureKit
  live background monitor + interactive Take Over / Return-to-Agent panel
  (http://127.0.0.1:47590) whenever controlling macOS native desktop apps or
  off-screen browser sessions. Use for macOS computer use, background app
  automation, live browser-panel monitoring, visual window switching, or
  human-in-the-loop login/MFA/CAPTCHA handoffs across Antigravity, Claude Code,
  Codex, Cursor, and Grok.
---

# Cua Driver Live Panel (macOS)

Run macOS desktop computer use strictly in the background via the local
`cua-driver` MCP server while streaming the target window live at up to 120 Hz
(ScreenCaptureKit + VideoToolbox H.264 -> WebSocket -> WebCodecs `<canvas>`)
inside your coding platform's Browser Panel (`http://127.0.0.1:47590`), with
zero foreground focus stealing and instant human **Take Over** / **Return to
Agent** handoff.

## Prerequisites

1. macOS 14+ (Apple Silicon recommended) with Xcode Command Line Tools
   (`swiftc`) and `python3`.
2. `cua-driver` installed and permissions granted:
   ```bash
   /bin/bash -c "$(curl -fsSL https://cua.ai/driver/install.sh)"
   cua-driver permissions grant
   ```
   Enable **CuaDriver** in **System Settings -> Privacy & Security ->
   Accessibility** and **Screen & System Audio Recording**.
3. `cua-live-viewer` installed (`~/.local/bin/cua-live-viewer`). If missing,
   run `install.sh` from this repository.

## Mandatory Live Panel Workflow

Whenever you control a native macOS app via `cua-driver` (or browse off-screen
via `ego-browser`), follow this sequence:

1. **Locate or launch the target window in the background** (never foreground
   or move the user's physical cursor):
   - Native macOS app: `cua-driver` MCP `list_windows` or `launch_app` to get
     exact `pid` and `window_id`. Keep actions in `delivery_mode: "background"`
     (and use `agent_display` virtual displays when helpful).
   - Off-screen `ego-browser`: create or reuse a `taskSpace` (`spaceId`,
     `page` label).
2. **Attach the live viewer to that exact target**:
   - Native macOS app:
     ```bash
     ~/.local/bin/cua-live-viewer watch --pid <PID> --window-id <WID> --app "<App>"
     ```
   - Off-screen `ego-browser`:
     ```bash
     ~/.local/bin/cua-live-viewer watch-ego --space <SPACE_ID> --page <PAGE_LABEL> --app "<Title>"
     ```
   The CLI reuses the single local server on `http://127.0.0.1:47590`, switches
   targets immediately, and auto-restarts stale daemon versions.
3. **Open `http://127.0.0.1:47590` in the coding platform's Browser Panel**
   (or surface the URL in CLI-only clients) so the user can monitor live,
   switch windows visually (`Cmd+K` Carousel / Gallery / List), zoom smoothly,
   or click **Take Over** at any time.

## Human-in-the-Loop Takeover & Auto-Resume

When automation hits a login form, MFA/2FA prompt, CAPTCHA, consent screen, or
any manual step:

1. Stop automated attempts against the gate immediately.
2. Ask the user to click **Take Over** in `http://127.0.0.1:47590`, complete
   the manual step, and click **Return to Agent** when finished.
3. Wait for the sanitized handoff prompt:
   ```bash
   ~/.local/bin/cua-live-viewer wait-handoff --prompt-only --timeout 600
   ```
   When the user clicks **Return to Agent**, `wait-handoff` prints:
   - The target window/page taken over and duration
   - Detected before/after state transitions (URL/title/auth changes)
   - A compressed timeline of user actions with password/OTP/sensitive fields
     automatically redacted (`[redacted]`)
4. Re-inspect the live state via `cua-driver` or `ego-browser` and resume the
   task automatically.

To inspect the most recent handoff without blocking:

```bash
~/.local/bin/cua-live-viewer handoff --prompt-only
```

## Control Modes Inside the Panel

- **`Mode: BG` (default)**: 100% silent background control with zero focus
  steal. Uses per-window macOS Accessibility (`_AXUIElementGetWindow` +
  geometric hit-testing: `AXPress`, `AXSelectedRows` for Finder/Xcode sidebars,
  `AXSelectedChildren` + `AXOpen` for Finder items, `AXScrollBar` /
  `AXScrollToVisible` for scrolling, `AXSelectedText`/`AXValue` for text
  fields) and direct CDP for `ego-browser`.
- **`Mode: Full` (explicit user opt-in)**: Brief cursor-preserving native HID
  dispatch for non-AX surfaces (such as WebGL canvases, Figma, or custom GPU
  views) when the user explicitly toggles it on during manual takeover.

## Operational Commands

```bash
~/.local/bin/cua-live-viewer status    # JSON status (version, mode, fps, url, ws_clients)
~/.local/bin/cua-live-viewer stop      # Cleanly stop background daemon
```

## Guardrails

- Binds strictly to `127.0.0.1` (never exposed to LAN/public interfaces).
- Never log raw passwords, OTP codes, or sensitive form inputs in handoffs.
- Never solve or bypass CAPTCHAs, MFA, or access controls automatically —
  always hand off to the user via **Take Over** / **Return to Agent**.
- When no Browser Panel WebSocket client is connected for 6 seconds, capture
  auto-pauses cleanly to keep idle CPU/GPU usage near zero.
