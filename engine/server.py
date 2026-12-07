#!/usr/bin/env python3
"""cua-live-viewer v4.0 — 120Hz Hardware H.264 ScreenCaptureKit + Visual Thumbnail Switcher
(Carousel / Gallery / List + Arrow-Key Nav) + Free Zoom/Pan + Reliable Electron/AppKit Background Control
+ Take Over / Return-to-Agent Handoff.

Unified URL: http://127.0.0.1:47590

CLI:
  cua-live-viewer watch --pid <PID> --window-id <WID> [--app <NAME>]
  cua-live-viewer watch-ego --space <SPACE_ID> [--page p1] [--app <NAME>]
  cua-live-viewer wait-handoff [--timeout 600] [--prompt-only]
  cua-live-viewer handoff [--prompt-only]
  cua-live-viewer status
  cua-live-viewer stop
"""

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

DEFAULT_PORT = 47590
VIEWER_VERSION = "5.2.0"
STATE_DIR = os.path.expanduser("~/.cua-driver")
PID_FILE = os.path.join(STATE_DIR, "live-viewer.pid")
LOG_FILE = os.path.join(STATE_DIR, "live-viewer.log")
HANDOFF_FILE = os.path.join(STATE_DIR, "last-handoff.json")
BASE_DIR = os.path.dirname(os.path.realpath(__file__))
STREAM_ENGINE_SRC = os.path.join(BASE_DIR, "StreamEngine.swift")
STREAM_ENGINE_BIN = os.environ.get("CUA_STREAM_ENGINE_BIN") or os.path.join(BASE_DIR, "cua-stream-engine")
WS_MAGIC = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def ensure_stream_engine() -> str:
    """Compile StreamEngine.swift locally if binary is missing or older than source."""
    needs_build = not os.path.exists(STREAM_ENGINE_BIN)
    if not needs_build and os.path.exists(STREAM_ENGINE_SRC):
        needs_build = os.path.getmtime(STREAM_ENGINE_SRC) > os.path.getmtime(STREAM_ENGINE_BIN)
    if not needs_build:
        return STREAM_ENGINE_BIN
    if not os.path.exists(STREAM_ENGINE_SRC):
        raise FileNotFoundError(f"Missing Swift source: {STREAM_ENGINE_SRC}")
    swiftc = shutil.which("swiftc")
    if not swiftc:
        raise RuntimeError("swiftc not found; install Xcode Command Line Tools (`xcode-select --install`)")
    tmp_out = STREAM_ENGINE_BIN + ".tmp"
    cmd = [
        swiftc, "-O", STREAM_ENGINE_SRC,
        "-framework", "AppKit",
        "-framework", "ApplicationServices",
        "-framework", "CoreGraphics",
        "-framework", "CoreMedia",
        "-framework", "CoreVideo",
        "-framework", "ScreenCaptureKit",
        "-framework", "VideoToolbox",
        "-o", tmp_out,
    ]
    subprocess.run(cmd, check=True)
    os.chmod(tmp_out, 0o755)
    os.replace(tmp_out, STREAM_ENGINE_BIN)
    return STREAM_ENGINE_BIN


# ---------------------------------------------------------------------------
# Pure-stdlib RFC 6455 WebSocket Framing
# ---------------------------------------------------------------------------

class WebSocketClient:
    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.send_lock = threading.Lock()
        self.closed = False
        self.needs_keyframe = True
        try:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception:
            pass

    def _encode_frame(self, opcode: int, payload: bytes) -> bytes:
        n = len(payload)
        hdr = bytearray([0x80 | (opcode & 0x0F)])
        if n < 126:
            hdr.append(n)
        elif n < 65536:
            hdr.append(126)
            hdr.extend(struct.pack(">H", n))
        else:
            hdr.append(127)
            hdr.extend(struct.pack(">Q", n))
        return bytes(hdr) + payload

    def send_binary(self, data: bytes) -> bool:
        if self.closed:
            return False
        frame = self._encode_frame(0x2, data)
        with self.send_lock:
            try:
                self.sock.sendall(frame)
                return True
            except Exception:
                self.closed = True
                return False

    def send_text(self, text: str) -> bool:
        if self.closed:
            return False
        frame = self._encode_frame(0x1, text.encode("utf-8"))
        with self.send_lock:
            try:
                self.sock.sendall(frame)
                return True
            except Exception:
                self.closed = True
                return False

    def send_pong(self, payload: bytes) -> None:
        if self.closed:
            return
        frame = self._encode_frame(0xA, payload)
        with self.send_lock:
            try:
                self.sock.sendall(frame)
            except Exception:
                self.closed = True

    def recv_exact(self, n: int) -> bytes | None:
        buf = bytearray()
        while len(buf) < n:
            try:
                chunk = self.sock.recv(n - len(buf))
            except Exception:
                return None
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def read_message(self) -> tuple[int, bytes] | None:
        hdr = self.recv_exact(2)
        if not hdr:
            return None
        b0, b1 = hdr[0], hdr[1]
        opcode = b0 & 0x0F
        masked = (b1 & 0x80) != 0
        length = b1 & 0x7F
        if length == 126:
            ext = self.recv_exact(2)
            if not ext:
                return None
            length = struct.unpack(">H", ext)[0]
        elif length == 127:
            ext = self.recv_exact(8)
            if not ext:
                return None
            length = struct.unpack(">Q", ext)[0]
        mask_key = self.recv_exact(4) if masked else None
        if masked and not mask_key:
            return None
        payload = self.recv_exact(length) if length > 0 else b""
        if payload is None:
            return None
        if masked and mask_key:
            arr = bytearray(payload)
            for i in range(len(arr)):
                arr[i] ^= mask_key[i & 3]
            payload = bytes(arr)
        return (opcode, payload)

    def close(self) -> None:
        self.closed = True
        try:
            self.sock.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Native Swift 120Hz ScreenCaptureKit + VideoToolbox H.264 + Thumbnails + Input
# ---------------------------------------------------------------------------

class NativeStreamEngine:
    def __init__(self, on_packet):
        self.on_packet = on_packet
        self.lock = threading.Lock()
        engine_bin = ensure_stream_engine()
        self.proc = subprocess.Popen(
            [engine_bin],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        self.running = True
        self.thread = threading.Thread(target=self._reader_loop, daemon=True)
        self.thread.start()

    def send_cmd(self, obj: dict) -> None:
        if not self.running or self.proc.poll() is not None:
            return
        line = (json.dumps(obj) + "\n").encode("utf-8")
        with self.lock:
            try:
                assert self.proc.stdin is not None
                self.proc.stdin.write(line)
                self.proc.stdin.flush()
            except Exception:
                pass

    def _read_exact(self, n: int) -> bytes | None:
        assert self.proc.stdout is not None
        buf = bytearray()
        while len(buf) < n:
            chunk = self.proc.stdout.read(n - len(buf))
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def _reader_loop(self) -> None:
        while self.running:
            hdr = self._read_exact(5)
            if not hdr:
                break
            pkt_type = hdr[0]
            length = struct.unpack(">I", hdr[1:])[0]
            payload = self._read_exact(length) if length > 0 else b""
            if payload is None:
                break
            self.on_packet(pkt_type, payload)

    def close(self) -> None:
        self.running = False
        try:
            self.send_cmd({"cmd": "quit"})
            self.proc.terminate()
            self.proc.wait(timeout=1.5)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Off-screen ego-browser Zero-Disk TCP Binary Streamer + Fast CDP Input
# ---------------------------------------------------------------------------

class EgoStreamEngine:
    def __init__(self, space_id: int, page_label: str, quality: int, on_jpeg, on_event):
        self.space_id = space_id
        self.page_label = page_label
        self.quality = quality
        self.on_jpeg = on_jpeg
        self.on_event = on_event
        self.running = True
        self.conn_lock = threading.Lock()
        self.conn: socket.socket | None = None

        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.tcp_port = self.srv.getsockname()[1]

        ego_bin = shutil.which("ego-browser") or os.path.expanduser("~/.local/bin/ego-browser")
        script = f"""
const net = await import("node:net");
const task = await taskSpace({int(space_id)});
const page = task.page({json.dumps(page_label)});
const sock = net.createConnection({self.tcp_port}, "127.0.0.1");
sock.setNoDelay(true);

function sendPkt(type, buf) {{
  if (sock.destroyed) return;
  const hdr = Buffer.allocUnsafe(5);
  hdr[0] = type;
  hdr.writeUInt32BE(buf.length, 1);
  sock.write(Buffer.concat([hdr, buf]));
}}
function sendEvent(obj) {{
  sendPkt(5, Buffer.from(JSON.stringify(obj), "utf8"));
}}

let cachedVp = {{ w: 1280, h: 800, ts: 0 }};
async function getViewport() {{
  if (Date.now() - cachedVp.ts < 3000) return cachedVp;
  try {{
    const m = await page.cdp("Page.getLayoutMetrics", {{}});
    const vp = m.cssVisualViewport || m.visualViewport || m.layoutViewport || {{}};
    cachedVp = {{ w: vp.clientWidth || 1280, h: vp.clientHeight || 800, ts: Date.now() }};
  }} catch (_) {{}}
  return cachedVp;
}}

let inputQueue = [];
let busyInput = false;
let lastCursorCheck = 0;
let capturePaused = false;

async function handleCmd(c) {{
  const {{ w, h }} = await getViewport();
  const x = Math.round((c.nx ?? 0.5) * w);
  const y = Math.round((c.ny ?? 0.5) * h);
  if (c.type === "move") {{
    await page.cdp("Input.dispatchMouseEvent", {{ type: "mouseMoved", x, y }});
    const now = Date.now();
    if (now - lastCursorCheck > 80) {{
      lastCursorCheck = now;
      try {{
        const cur = await page.evaluate(([px, py]) => {{
          const el = document.elementFromPoint(px, py);
          return el ? getComputedStyle(el).cursor : "default";
        }}, [x, y]);
        sendEvent({{ event: "cursor", cursor: cur || "default" }});
      }} catch (_) {{}}
    }}
  }} else if (c.type === "down") {{
    const btn = c.button === 2 ? "right" : (c.button === 1 ? "middle" : "left");
    await page.cdp("Input.dispatchMouseEvent", {{ type: "mouseMoved", x, y }});
    await page.cdp("Input.dispatchMouseEvent", {{ type: "mousePressed", x, y, button: btn, clickCount: 1 }});
  }} else if (c.type === "drag") {{
    await page.cdp("Input.dispatchMouseEvent", {{ type: "mouseMoved", x, y, buttons: 1 }});
  }} else if (c.type === "up") {{
    const btn = c.button === 2 ? "right" : (c.button === 1 ? "middle" : "left");
    await page.cdp("Input.dispatchMouseEvent", {{ type: "mouseReleased", x, y, button: btn, clickCount: 1 }});
  }} else if (c.type === "click" || c.type === "dblclick") {{
    const btn = c.button === 2 ? "right" : (c.button === 1 ? "middle" : "left");
    const clicks = c.type === "dblclick" ? 2 : 1;
    await page.cdp("Input.dispatchMouseEvent", {{ type: "mouseMoved", x, y }});
    await page.cdp("Input.dispatchMouseEvent", {{ type: "mousePressed", x, y, button: btn, clickCount: clicks }});
    await page.cdp("Input.dispatchMouseEvent", {{ type: "mouseReleased", x, y, button: btn, clickCount: clicks }});
    try {{
      const info = await page.evaluate(([px, py]) => {{
        const el = document.elementFromPoint(px, py);
        if (!el) return null;
        const label = (el.getAttribute("aria-label") || el.getAttribute("placeholder") || el.getAttribute("name") || (el.innerText || "").trim()).replace(/\\s+/g, " ").slice(0, 60);
        return {{ label, tag: (el.tagName || "").toLowerCase() }};
      }}, [x, y]);
      sendEvent({{ event: "recorded", kind: c.type, x, y, button: btn, target: info }});
    }} catch (_) {{}}
  }} else if (c.type === "wheel") {{
    await page.cdp("Input.dispatchMouseEvent", {{
      type: "mouseWheel",
      x,
      y,
      deltaX: Number(c.dx || 0),
      deltaY: Number(c.dy || 0),
    }});
    sendEvent({{ event: "recorded", kind: "scroll", dx: Math.round(c.dx || 0), dy: Math.round(c.dy || 0) }});
  }} else if (c.type === "key") {{
    const key = String(c.key || "");
    const special = {{
      Enter: {{ code: "Enter", windowsVirtualKeyCode: 13, text: "\\r" }},
      Backspace: {{ code: "Backspace", windowsVirtualKeyCode: 8 }},
      Tab: {{ code: "Tab", windowsVirtualKeyCode: 9 }},
      Escape: {{ code: "Escape", windowsVirtualKeyCode: 27 }},
      ArrowUp: {{ code: "ArrowUp", windowsVirtualKeyCode: 38 }},
      ArrowDown: {{ code: "ArrowDown", windowsVirtualKeyCode: 40 }},
      ArrowLeft: {{ code: "ArrowLeft", windowsVirtualKeyCode: 37 }},
      ArrowRight: {{ code: "ArrowRight", windowsVirtualKeyCode: 39 }},
      Delete: {{ code: "Delete", windowsVirtualKeyCode: 46 }},
      " ": {{ code: "Space", windowsVirtualKeyCode: 32, text: " " }},
    }};
    const info = special[key] || {{}};
    if (key.length === 1 && !c.ctrl && !c.meta && !c.alt) {{
      await page.cdp("Input.insertText", {{ text: key }});
      try {{
        const active = await page.evaluate(() => {{
          const el = document.activeElement;
          if (!el) return {{ sensitive: false, label: "" }};
          const type = (el.getAttribute("type") || "").toLowerCase();
          const ac = (el.getAttribute("autocomplete") || "").toLowerCase();
          const name = (el.getAttribute("name") || "").toLowerCase();
          const label = (el.getAttribute("aria-label") || el.getAttribute("placeholder") || el.getAttribute("name") || el.tagName || "").slice(0, 40);
          const sensitive = type === "password" || /password|one-time-code|otp|pin|cc-|cvv|secret|token/.test(ac + " " + name + " " + label.toLowerCase());
          return {{ sensitive, label }};
        }});
        sendEvent({{ event: "recorded", kind: "type", field: active.label, sensitive: !!active.sensitive }});
      }} catch (_) {{}}
    }} else {{
      const mods = (c.alt ? 1 : 0) | (c.ctrl ? 2 : 0) | (c.meta ? 4 : 0) | (c.shift ? 8 : 0);
      await page.cdp("Input.dispatchKeyEvent", {{
        type: info.text ? "keyDown" : "rawKeyDown",
        key,
        code: info.code || key,
        windowsVirtualKeyCode: info.windowsVirtualKeyCode || 0,
        text: info.text || "",
        modifiers: mods,
      }});
      await page.cdp("Input.dispatchKeyEvent", {{
        type: "keyUp",
        key,
        code: info.code || key,
        windowsVirtualKeyCode: info.windowsVirtualKeyCode || 0,
        modifiers: mods,
      }});
      sendEvent({{ event: "recorded", kind: "key", key }});
    }}
  }} else if (c.type === "goto" && c.url) {{
    let url = String(c.url).trim();
    if (!/^https?:\\/\\//i.test(url)) url = "https://" + url;
    await page.goto(url);
    sendEvent({{ event: "recorded", kind: "goto", url }});
  }} else if (c.type === "back") {{
    await page.evaluate(() => history.back());
    sendEvent({{ event: "recorded", kind: "back" }});
  }} else if (c.type === "forward") {{
    await page.evaluate(() => history.forward());
    sendEvent({{ event: "recorded", kind: "forward" }});
  }} else if (c.type === "pause") {{
    capturePaused = true;
  }} else if (c.type === "resume") {{
    capturePaused = false;
  }} else if (c.type === "reload") {{
    await page.reload();
    sendEvent({{ event: "recorded", kind: "reload" }});
  }}
}}

async function drainInput() {{
  if (busyInput) return;
  busyInput = true;
  try {{
    while (inputQueue.length > 0) {{
      const next = inputQueue.shift();
      if (next.type === "move") {{
        while (inputQueue.length > 0 && inputQueue[0].type === "move") {{
          Object.assign(next, inputQueue.shift());
        }}
      }} else if (next.type === "wheel") {{
        while (inputQueue.length > 0 && inputQueue[0].type === "wheel") {{
          const m = inputQueue.shift();
          next.dx = (next.dx || 0) + (m.dx || 0);
          next.dy = (next.dy || 0) + (m.dy || 0);
          next.nx = m.nx; next.ny = m.ny;
        }}
      }}
      await handleCmd(next);
    }}
  }} catch (_) {{}}
  busyInput = false;
}}

let lineBuf = "";
sock.on("data", (chunk) => {{
  lineBuf += chunk.toString("utf8");
  let idx;
  while ((idx = lineBuf.indexOf("\\n")) >= 0) {{
    const line = lineBuf.slice(0, idx).trim();
    lineBuf = lineBuf.slice(idx + 1);
    if (!line) continue;
    try {{
      inputQueue.push(JSON.parse(line));
      drainInput();
    }} catch (_) {{}}
  }}
}});

let tick = 0;
while (!sock.destroyed) {{
  if (inputQueue.length > 0) {{
    await drainInput();
  }}
  if (capturePaused) {{
    await new Promise(r => setTimeout(r, 150));
    continue;
  }}
  try {{
    const res = await page.cdp("Page.captureScreenshot", {{
      format: "jpeg",
      quality: {int(quality)},
      optimizeForSpeed: true,
    }});
    if (res && res.data) {{
      sendPkt(4, Buffer.from(res.data, "base64"));
    }}
    if (tick % 12 === 0) {{
      const meta = await page.evaluate(() => ({{
        url: location.href,
        title: document.title,
        hasPassword: !!document.querySelector('input[type="password"]'),
        hasSignOut: /sign out|log out|logout|account|profile/i.test(document.body?.innerText?.slice(0, 3000) || ""),
      }}));
      sendEvent({{ event: "meta", meta }});
    }}
    tick++;
  }} catch (_) {{
    await new Promise(r => setTimeout(r, 200));
  }}
}}
"""
        self.proc = subprocess.Popen(
            [ego_bin, "nodejs"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert self.proc.stdin is not None
        self.proc.stdin.write(script)
        self.proc.stdin.close()
        self.thread = threading.Thread(target=self._accept_and_read, daemon=True)
        self.thread.start()

    def _recv_exact(self, s: socket.socket, n: int) -> bytes | None:
        buf = bytearray()
        while len(buf) < n:
            try:
                chunk = s.recv(n - len(buf))
            except Exception:
                return None
            if not chunk:
                return None
            buf.extend(chunk)
        return bytes(buf)

    def _accept_and_read(self) -> None:
        try:
            self.srv.settimeout(8.0)
            conn, _ = self.srv.accept()
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            conn.settimeout(None)
            with self.conn_lock:
                self.conn = conn
            while self.running:
                hdr = self._recv_exact(conn, 5)
                if not hdr:
                    break
                pkt_type = hdr[0]
                length = struct.unpack(">I", hdr[1:])[0]
                payload = self._recv_exact(conn, length) if length > 0 else b""
                if payload is None:
                    break
                if pkt_type == 4:
                    self.on_jpeg(payload)
                elif pkt_type == 5:
                    try:
                        self.on_event(json.loads(payload.decode("utf-8")))
                    except Exception:
                        pass
        except Exception:
            pass
        finally:
            if self.running and self.proc.poll() not in (None, 0):
                try:
                    err_txt = (self.proc.stderr.read() if self.proc.stderr else "").strip()
                    first_line = next((l.strip() for l in err_txt.splitlines() if l.strip()), "ego-browser exited")
                    self.on_event({"event": "error", "message": first_line[:160]})
                except Exception:
                    pass
            try:
                self.srv.close()
            except Exception:
                pass

    def send_cmd(self, payload: dict) -> None:
        with self.conn_lock:
            c = self.conn
        if c is None:
            return
        try:
            c.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        except Exception:
            pass

    def close(self) -> None:
        self.running = False
        with self.conn_lock:
            if self.conn is not None:
                try:
                    self.conn.close()
                except Exception:
                    pass
                self.conn = None
        try:
            self.srv.close()
        except Exception:
            pass
        try:
            self.proc.terminate()
            self.proc.wait(timeout=1.5)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Action Summarizer & State Diff Signals
# ---------------------------------------------------------------------------

def summarize_actions(events: list[dict]) -> list[str]:
    lines: list[str] = []
    type_buf = {"count": 0, "field": "", "sensitive": False}
    scroll_buf = {"count": 0, "dy": 0}

    def flush_type():
        if type_buf["count"] > 0:
            field = type_buf["field"] or "input"
            if type_buf["sensitive"]:
                lines.append(f"Typed into sensitive/password field ({field}) [redacted]")
            else:
                lines.append(f"Typed {type_buf['count']} chars into {field}")
            type_buf["count"] = 0
            type_buf["field"] = ""
            type_buf["sensitive"] = False

    def flush_scroll():
        if scroll_buf["count"] > 0:
            direction = "down" if scroll_buf["dy"] >= 0 else "up"
            lines.append(f"Scrolled {direction} ({scroll_buf['count']}x)")
            scroll_buf["count"] = 0
            scroll_buf["dy"] = 0

    for ev in events:
        k = ev.get("kind")
        if k == "type":
            flush_scroll()
            field = ev.get("field") or "input"
            sens = bool(ev.get("sensitive"))
            if type_buf["count"] > 0 and (type_buf["field"] != field or type_buf["sensitive"] != sens):
                flush_type()
            type_buf["count"] += 1
            type_buf["field"] = field
            type_buf["sensitive"] = sens
            continue
        if k == "scroll":
            flush_type()
            scroll_buf["count"] += 1
            scroll_buf["dy"] += int(ev.get("dy", 0))
            continue

        flush_type()
        flush_scroll()
        if k in ("click", "dblclick"):
            tgt = ev.get("target") or {}
            label = ev.get("label") or tgt.get("label") or tgt.get("role") or tgt.get("tag") or ""
            btn = ev.get("button", "left")
            verb = "Double-clicked" if k == "dblclick" else ("Right-clicked" if btn == "right" else "Clicked")
            if label:
                lines.append(f'{verb} "{label}"')
            else:
                lines.append(f"{verb} window")
        elif k == "key":
            lines.append(f"Pressed {ev.get('key')}")
        elif k == "goto":
            lines.append(f"Navigated to {ev.get('url')}")
        elif k in ("back", "forward", "reload"):
            lines.append(f"Browser {k}")
        elif k == "switch_window":
            lines.append(f"Switched viewer to {ev.get('app')}")

    flush_type()
    flush_scroll()
    return lines[-30:]


def detect_state_signals(before: dict, after: dict, actions: list[str]) -> list[str]:
    signals: list[str] = []
    b_url, a_url = before.get("url", ""), after.get("url", "")
    b_title, a_title = before.get("title", ""), after.get("title", "")
    if b_url and a_url and b_url != a_url:
        signals.append(f"URL changed: {b_url} -> {a_url}")
        if re.search(r"login|signin|sign-in|auth|oauth|verify|challenge", b_url, re.I) and not re.search(
            r"login|signin|sign-in|auth|oauth|verify|challenge", a_url, re.I
        ):
            signals.append("Likely completed login/auth transition (left auth URL)")
    if b_title and a_title and b_title != a_title:
        signals.append(f'Page title changed: "{b_title}" -> "{a_title}"')
    if before.get("hasPassword") and not after.get("hasPassword"):
        signals.append("Password field is no longer present (possible login success)")
    if not before.get("hasSignOut") and after.get("hasSignOut"):
        signals.append("Signed-in indicators now visible on page")
    if not signals and actions:
        signals.append("User interacted directly on the same view/window")
    return signals


# ---------------------------------------------------------------------------
# Unified 120Hz Stream, Thumbnail Cache & Takeover Hub
# ---------------------------------------------------------------------------

class LiveHub:
    def __init__(
        self,
        mode: str,
        pid: int,
        window_id: int,
        ego_space: int,
        ego_page: str,
        app_name: str,
        fps: int,
        quality: int,
    ):
        self.mode = mode
        self.pid = pid
        self.window_id = window_id
        self.ego_space = ego_space
        self.ego_page = ego_page
        self.app_name = app_name
        self.target_fps = fps
        self.quality = quality

        self.clients_lock = threading.Lock()
        self.clients: list[WebSocketClient] = []
        self.handoff_cond = threading.Condition()

        # Request/response waiters for native Swift window list & GPU thumbnails
        self.req_lock = threading.Lock()
        self.req_seq = 0
        self.win_waiters: dict[int, tuple[threading.Event, list]] = {}
        self.thumb_waiters: dict[int, tuple[threading.Event, list]] = {}
        self.thumb_cache: dict[int, tuple[float, bytes]] = {}  # wid -> (ts, jpeg)
        self.ego_thumb_cache: dict[int, tuple[float, bytes]] = {}  # space -> (ts, jpeg)
        self.ego_spaces_cache: tuple[float, list[dict]] = (0.0, [])
        self.control_mode: str = "bg"  # "bg" (pure silent background) or "full" (brief foreground HID for non-AX canvases)
        self.last_feedback: str = ""
        self.capture_paused: bool = False
        self._idle_timer: threading.Timer | None = None

        self.latest_avcc: bytes | None = None
        self.latest_jpeg: bytes | None = None
        self.frame_seq = 0
        self.fps_window: list[float] = []
        self.actual_fps = 0.0
        self.last_error: str | None = None
        self.current_meta: dict = {"url": "", "title": app_name, "hasPassword": False, "hasSignOut": False}
        self.running = True

        # Takeover & Handoff state
        self.takeover_active = False
        self.takeover_started_at: float | None = None
        self.takeover_before: dict = {}
        self.recorded_events: list[dict] = []
        self.handoff_seq = 0
        self.last_handoff: dict | None = None
        self.waiting_agents = 0

        self.native = NativeStreamEngine(self._on_native_packet)
        self.ego: EgoStreamEngine | None = None

        if mode == "ego" and ego_space > 0:
            self._start_ego(ego_space, ego_page)
        elif window_id > 0:
            self.native.send_cmd({"cmd": "watch", "window_id": window_id, "pid": pid, "fps": fps})

    def _next_req_id(self) -> int:
        with self.req_lock:
            self.req_seq += 1
            return self.req_seq

    def _record_fps(self) -> None:
        now = time.monotonic()
        self.fps_window.append(now)
        cutoff = now - 1.0
        while self.fps_window and self.fps_window[0] < cutoff:
            self.fps_window.pop(0)
        self.actual_fps = float(len(self.fps_window))
        self.frame_seq += 1

    def _broadcast_binary(self, pkt: bytes, is_config: bool = False, is_key: bool = False, is_jpeg: bool = False) -> None:
        with self.clients_lock:
            clients = list(self.clients)
        dead: list[WebSocketClient] = []
        for ws in clients:
            if is_jpeg:
                ws.needs_keyframe = False
                if not ws.send_binary(pkt):
                    dead.append(ws)
            elif is_config:
                if not ws.send_binary(pkt):
                    dead.append(ws)
            else:
                if ws.needs_keyframe:
                    if not is_key:
                        continue
                    ws.needs_keyframe = False
                if not ws.send_binary(pkt):
                    dead.append(ws)
        if dead:
            with self.clients_lock:
                for ws in dead:
                    if ws in self.clients:
                        self.clients.remove(ws)

    def _broadcast_json(self, obj: dict) -> None:
        txt = json.dumps(obj)
        with self.clients_lock:
            clients = list(self.clients)
        dead = [ws for ws in clients if not ws.send_text(txt)]
        if dead:
            with self.clients_lock:
                for ws in dead:
                    if ws in self.clients:
                        self.clients.remove(ws)

    def _on_native_packet(self, pkt_type: int, payload: bytes) -> None:
        if pkt_type == 0x06 and len(payload) >= 8:
            req_id, wid = struct.unpack(">II", payload[:8])
            jpg = payload[8:]
            if jpg:
                now = time.monotonic()
                self.thumb_cache[wid] = (now, jpg)
                if len(self.thumb_cache) > 40:
                    stale = [k for k, (t, _) in self.thumb_cache.items() if now - t > 60.0]
                    for k in stale:
                        self.thumb_cache.pop(k, None)
                    while len(self.thumb_cache) > 40:
                        self.thumb_cache.pop(next(iter(self.thumb_cache)))
            with self.req_lock:
                waiter = self.thumb_waiters.pop(req_id, None)
            if waiter:
                ev, box = waiter
                box.append(jpg)
                ev.set()
            return

        if pkt_type == 0x05:
            try:
                ev = json.loads(payload.decode("utf-8"))
                et = ev.get("event")
                if et == "error":
                    self.last_error = ev.get("message")
                elif et == "started":
                    self.last_error = None
                elif et == "action_feedback":
                    method = ev.get("method", "")
                    lbl = ev.get("label", "")
                    kind = ev.get("kind", "click")
                    self.last_feedback = method
                    if self.takeover_active and kind in ("click", "dblclick") and lbl:
                        self._append_recorded({"kind": kind, "label": lbl})
                    self._broadcast_json({"type": "feedback", "method": method, "label": lbl})
                elif et == "windows_list":
                    req_id = int(ev.get("req_id", 0))
                    with self.req_lock:
                        waiter = self.win_waiters.pop(req_id, None)
                    if waiter:
                        flag, box = waiter
                        box.append(ev.get("windows") or [])
                        flag.set()
            except Exception:
                pass
            return

        if self.mode != "cua":
            return

        frame = bytes([pkt_type]) + payload
        if pkt_type == 0x01:
            self.latest_avcc = frame
            self._broadcast_binary(frame, is_config=True)
        elif pkt_type == 0x02:
            self._record_fps()
            self._broadcast_binary(frame, is_key=True)
        elif pkt_type == 0x03:
            self._record_fps()
            self._broadcast_binary(frame)

    def _on_ego_jpeg(self, jpeg_bytes: bytes) -> None:
        if self.mode != "ego":
            return
        self.latest_jpeg = jpeg_bytes
        self.last_error = None
        self._record_fps()
        self._broadcast_binary(b"\x04" + jpeg_bytes, is_jpeg=True)

    def _on_ego_event(self, ev: dict) -> None:
        et = ev.get("event")
        if et == "error":
            self.last_error = ev.get("message") or "ego-browser error"
        elif et == "meta":
            self.current_meta = ev.get("meta") or self.current_meta
        elif et == "cursor":
            self._broadcast_json({"type": "cursor", "cursor": ev.get("cursor", "default")})
        elif et == "recorded" and self.takeover_active:
            self._append_recorded(ev)

    def _stop_ego(self) -> None:
        if self.ego is not None:
            self.ego.close()
            self.ego = None

    def _start_ego(self, space_id: int, page_label: str) -> None:
        self._stop_ego()
        self.ego = EgoStreamEngine(
            space_id, page_label, self.quality, self._on_ego_jpeg, self._on_ego_event
        )

    def _append_recorded(self, ev: dict) -> None:
        if len(self.recorded_events) >= 2000:
            del self.recorded_events[:500]
        self.recorded_events.append(ev)

    def _pause_if_idle(self) -> None:
        with self.clients_lock:
            if len(self.clients) > 0 or not self.running:
                return
        self.capture_paused = True
        self.fps_window.clear()
        self.actual_fps = 0.0
        if self.mode == "cua":
            self.native.send_cmd({"cmd": "stop"})
        elif self.mode == "ego" and self.ego is not None:
            self.ego.send_cmd({"type": "pause"})

    def _resume_capture(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None
        if not self.capture_paused:
            return
        self.capture_paused = False
        if self.mode == "cua" and self.window_id > 0:
            self.native.send_cmd({"cmd": "watch", "window_id": self.window_id, "pid": self.pid, "fps": self.target_fps})
        elif self.mode == "ego" and self.ego is not None:
            self.ego.send_cmd({"type": "resume"})

    def add_ws_client(self, ws: WebSocketClient) -> None:
        with self.clients_lock:
            self.clients.append(ws)
        self._resume_capture()
        if self.mode == "cua":
            if self.latest_avcc is not None:
                ws.send_binary(self.latest_avcc)
            self.native.send_cmd({"cmd": "keyframe"})
        elif self.mode == "ego" and self.latest_jpeg is not None:
            ws.send_binary(b"\x04" + self.latest_jpeg)
        ws.send_text(json.dumps({"type": "cursor", "cursor": "default"}))

    def remove_ws_client(self, ws: WebSocketClient) -> None:
        with self.clients_lock:
            if ws in self.clients:
                self.clients.remove(ws)
            remaining = len(self.clients)
        if remaining == 0 and self.running:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
            self._idle_timer = threading.Timer(6.0, self._pause_if_idle)
            self._idle_timer.daemon = True
            self._idle_timer.start()

    def set_cua_target(self, pid: int, window_id: int, app_name: str) -> None:
        if self.takeover_active:
            self._append_recorded({"kind": "switch_window", "app": app_name})
        self._stop_ego()
        self.mode = "cua"
        self.capture_paused = False
        self.pid = pid
        self.window_id = window_id
        self.app_name = app_name
        self.latest_avcc = None
        self.fps_window.clear()
        self.actual_fps = 0.0
        self.last_error = None
        self.current_meta = {"url": "", "title": app_name, "hasPassword": False, "hasSignOut": False}
        with self.clients_lock:
            for ws in self.clients:
                ws.needs_keyframe = True
        self._broadcast_json({"type": "cursor", "cursor": "default"})
        self.native.send_cmd({"cmd": "watch", "window_id": window_id, "pid": pid, "fps": self.target_fps})

    def set_ego_target(self, space_id: int, page_label: str, app_name: str) -> None:
        if self.takeover_active:
            self._append_recorded({"kind": "switch_window", "app": app_name})
        self.native.send_cmd({"cmd": "stop"})
        self.mode = "ego"
        self.capture_paused = False
        self.ego_space = space_id
        self.ego_page = page_label
        self.app_name = app_name
        self.latest_avcc = None
        self.fps_window.clear()
        self.actual_fps = 0.0
        self.last_error = None
        self._start_ego(space_id, page_label)

    def get_thumbnail(self, mode: str, wid: int = 0, space: int = 0, page: str = "p1", force_refresh: bool = False) -> bytes:
        if mode == "ego":
            if self.mode == "ego" and self.ego_space == space and self.latest_jpeg:
                return self.latest_jpeg
            if not force_refresh and space in self.ego_thumb_cache:
                ts, data = self.ego_thumb_cache[space]
                if time.monotonic() - ts < 15.0 and data:
                    return data
            if space > 0:
                ego_bin = shutil.which("ego-browser") or os.path.expanduser("~/.local/bin/ego-browser")
                try:
                    script = f'const t=await taskSpace({int(space)});const p=t.page({json.dumps(page)});const r=await p.cdp("Page.captureScreenshot",{{format:"jpeg",quality:55,optimizeForSpeed:true}});console.log("B64:"+r.data);'
                    proc = subprocess.run([ego_bin, "nodejs", "-e", script], capture_output=True, text=True, timeout=4.0)
                    raw = (proc.stderr or proc.stdout or "")
                    idx = raw.find("B64:")
                    if idx >= 0:
                        b64 = raw[idx + 4 :].splitlines()[0].strip()
                        jpg = base64.b64decode(b64)
                        if jpg:
                            self.ego_thumb_cache[space] = (time.monotonic(), jpg)
                            return jpg
                except Exception:
                    pass
            return self.latest_jpeg or b""
        if not force_refresh and wid in self.thumb_cache:
            ts, data = self.thumb_cache[wid]
            if time.monotonic() - ts < 12.0 and data:
                return data
        req_id = self._next_req_id()
        ev = threading.Event()
        box: list[bytes] = []
        with self.req_lock:
            self.thumb_waiters[req_id] = (ev, box)
        self.native.send_cmd({"cmd": "thumb", "req_id": req_id, "window_id": wid, "max_dim": 420})
        ev.wait(timeout=2.5)
        with self.req_lock:
            self.thumb_waiters.pop(req_id, None)
        return box[0] if box else b""

    def _discover_ego_spaces(self, force: bool = False) -> list[dict]:
        now = time.monotonic()
        ts, cached = self.ego_spaces_cache
        if not force and now - ts < 15.0:
            return cached
        ego_bin = shutil.which("ego-browser") or os.path.expanduser("~/.local/bin/ego-browser")
        if not os.path.exists(ego_bin):
            return cached
        try:
            proc = subprocess.run(
                [ego_bin, "nodejs", "-e", "console.log(JSON.stringify(await listTaskSpaces()));"],
                capture_output=True,
                text=True,
                timeout=3.0,
            )
            raw = (proc.stderr or proc.stdout or "").strip()
            # Find JSON array line
            idx = raw.find("[")
            if idx >= 0:
                spaces = json.loads(raw[idx:])
                out = []
                for s in spaces:
                    if s.get("ownership") != "agent":
                        continue
                    sid = int(s.get("id", -1))
                    if sid < 0:
                        continue
                    tabs = s.get("recentTabTitles") or []
                    title = (tabs[0] if tabs else "") or s.get("name") or f"Space {sid}"
                    out.append({"space": sid, "page": "p1", "name": s.get("name") or f"Space {sid}", "title": title})
                self.ego_spaces_cache = (now, out)
                return out
        except Exception:
            pass
        return cached

    def list_all_windows(self) -> list[dict]:
        items: list[dict] = []
        seen_spaces: set[int] = set()
        if self.ego_space > 0:
            seen_spaces.add(self.ego_space)
            items.append(
                {
                    "id": f"ego:{self.ego_space}:{self.ego_page}",
                    "mode": "ego",
                    "space": self.ego_space,
                    "page": self.ego_page,
                    "app": "ego-browser (CDP)",
                    "title": self.current_meta.get("title") or self.app_name,
                    "width": 1280,
                    "height": 800,
                    "thumb_url": f"/api/thumb?mode=ego&space={self.ego_space}&page={urllib.parse.quote(self.ego_page)}",
                }
            )
        for s in self._discover_ego_spaces():
            sid = s["space"]
            if sid in seen_spaces:
                continue
            seen_spaces.add(sid)
            items.append(
                {
                    "id": f"ego:{sid}:p1",
                    "mode": "ego",
                    "space": sid,
                    "page": "p1",
                    "app": "ego-browser (CDP)",
                    "title": f"{s['title']} · {s['name']}",
                    "width": 1280,
                    "height": 800,
                    "thumb_url": f"/api/thumb?mode=ego&space={sid}&page=p1",
                }
            )
        req_id = self._next_req_id()
        ev = threading.Event()
        box: list = []
        with self.req_lock:
            self.win_waiters[req_id] = (ev, box)
        self.native.send_cmd({"cmd": "list_windows", "req_id": req_id})
        ev.wait(timeout=3.0)
        with self.req_lock:
            self.win_waiters.pop(req_id, None)
        native_wins = box[0] if box else []
        for w in native_wins:
            pid = int(w["pid"])
            wid = int(w["window_id"])
            app = w["app"]
            title = w["title"]
            items.append(
                {
                    "id": f"cua:{pid}:{wid}",
                    "mode": "cua",
                    "pid": pid,
                    "window_id": wid,
                    "app": app,
                    "title": title,
                    "width": int(w.get("width", 0)),
                    "height": int(w.get("height", 0)),
                    "on_screen": bool(w.get("on_screen", True)),
                    "thumb_url": f"/api/thumb?mode=cua&wid={wid}",
                }
            )
        return items

    def _snapshot_state(self) -> dict:
        if self.mode == "ego":
            return {
                "mode": "ego",
                "app_name": self.app_name,
                "ego_space": self.ego_space,
                "ego_page": self.ego_page,
                "url": self.current_meta.get("url", ""),
                "title": self.current_meta.get("title", ""),
                "hasPassword": bool(self.current_meta.get("hasPassword", False)),
                "hasSignOut": bool(self.current_meta.get("hasSignOut", False)),
            }
        return {
            "mode": "cua",
            "app_name": self.app_name,
            "pid": self.pid,
            "window_id": self.window_id,
            "title": self.app_name,
        }

    def start_takeover(self) -> dict:
        self.takeover_active = True
        self.takeover_started_at = time.time()
        self.takeover_before = self._snapshot_state()
        self.recorded_events = []
        return {"ok": True, "takeover_active": True, "before": self.takeover_before}

    def return_to_agent(self, user_note: str = "") -> dict:
        time.sleep(0.15)
        after = self._snapshot_state()
        before = self.takeover_before or after
        duration = round(time.time() - (self.takeover_started_at or time.time()), 1)
        actions = summarize_actions(self.recorded_events)
        signals = detect_state_signals(before, after, actions)

        target_desc = (
            f'ego-browser (space {after.get("ego_space")}, page {after.get("ego_page")}, "{after.get("app_name")}")'
            if after.get("mode") == "ego"
            else f'macOS app "{after.get("app_name")}" (pid {after.get("pid")}, window {after.get("window_id")})'
        )
        prompt_lines = [
            f"[User Takeover Handoff] I took over {target_desc} for {duration}s and am returning control to you.",
        ]
        if user_note.strip():
            prompt_lines.append(f"User note: {user_note.strip()}")
        if signals:
            prompt_lines.append("Detected state changes:")
            for s in signals:
                prompt_lines.append(f"- {s}")
        if actions:
            prompt_lines.append("Recorded actions (sensitive inputs redacted):")
            for a in actions:
                prompt_lines.append(f"- {a}")
        else:
            prompt_lines.append("Recorded actions: (none recorded)")
        prompt_lines.append("Please inspect the updated state and proceed with the task accordingly.")
        prompt_text = "\n".join(prompt_lines)

        handoff = {
            "seq": self.handoff_seq + 1,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "duration_sec": duration,
            "target": after,
            "before": before,
            "after": after,
            "signals": signals,
            "actions": actions,
            "action_count": len(actions),
            "user_note": user_note.strip(),
            "prompt": prompt_text,
            "notified_waiting_agents": self.waiting_agents,
        }
        self.takeover_active = False
        self.takeover_started_at = None
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(HANDOFF_FILE, "w", encoding="utf-8") as f:
            json.dump(handoff, f, indent=2)

        with self.handoff_cond:
            self.handoff_seq += 1
            self.last_handoff = handoff
            self.handoff_cond.notify_all()
        return {"ok": True, "handoff": handoff}

    def wait_for_handoff(self, after_seq: int, timeout: float) -> dict | None:
        deadline = time.monotonic() + timeout
        with self.handoff_cond:
            self.waiting_agents += 1
            try:
                while self.running and self.handoff_seq <= after_seq:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        return None
                    self.handoff_cond.wait(timeout=min(rem, 1.0))
                return self.last_handoff if self.handoff_seq > after_seq else None
            finally:
                self.waiting_agents = max(0, self.waiting_agents - 1)

    def dispatch_input(self, payload: dict) -> dict:
        t = payload.get("type")
        if t != "move" and not self.takeover_active:
            self.start_takeover()

        if self.mode == "ego":
            if self.ego is None:
                return {"ok": False, "error": "ego stream not active"}
            self.ego.send_cmd(payload)
            if t != "move":
                self._broadcast_json({"type": "feedback", "method": "cdp", "label": ""})
            return {"ok": True, "mode": "ego", "takeover_active": self.takeover_active}

        cmd = dict(payload)
        cmd["cmd"] = "input"
        cmd["pid"] = self.pid
        cmd["window_id"] = self.window_id
        cmd["control_mode"] = payload.get("control_mode") or self.control_mode
        if self.takeover_active:
            if t == "wheel":
                self._append_recorded({"kind": "scroll", "dx": int(payload.get("dx", 0)), "dy": int(payload.get("dy", 0))})
            elif t == "key":
                key = str(payload.get("key", ""))
                if len(key) == 1 and not payload.get("ctrl") and not payload.get("meta") and not payload.get("alt"):
                    self._append_recorded({"kind": "type", "field": self.app_name, "sensitive": False})
                else:
                    self._append_recorded({"kind": "key", "key": key})
        self.native.send_cmd(cmd)
        return {"ok": True, "mode": "cua", "takeover_active": self.takeover_active}

    def stop(self) -> None:
        self.running = False
        self._stop_ego()
        self.native.close()
        with self.clients_lock:
            for ws in self.clients:
                ws.close()
            self.clients.clear()


# ---------------------------------------------------------------------------
# Studio Frontend: 120Hz WebCodecs + Visual Thumbnail Switcher + Free Zoom/Pan
# ---------------------------------------------------------------------------

HTML_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Cua Driver — Background Live</title>
<style>
  :root {
    --bg: #0b0e14;
    --panel: #131822;
    --card: #181f2c;
    --border: rgba(255, 255, 255, 0.09);
    --text: #e6edf7;
    --muted: #8b97ab;
    --live: #22c55e;
    --amber: #f59e0b;
    --accent: #3b82f6;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", system-ui, sans-serif;
    height: 100vh;
    display: flex;
    flex-direction: column;
    overflow: hidden;
  }
  header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 7px 12px;
    background: var(--panel);
    border-bottom: 1px solid var(--border);
    font-size: 12.5px;
    flex-wrap: wrap;
    z-index: 10;
  }
  .left, .center, .right { display: flex; align-items: center; gap: 6px; min-width: 0; flex-wrap: wrap; }
  .dot {
    width: 8px; height: 8px; border-radius: 50%;
    background: var(--live); box-shadow: 0 0 10px var(--live);
    flex-shrink: 0; animation: pulse 1.8s infinite;
  }
  .dot.recording { background: var(--amber); box-shadow: 0 0 10px var(--amber); }
  @keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.45; } }
  .btn {
    background: rgba(255, 255, 255, 0.06);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 7px;
    padding: 4px 9px;
    font-size: 12px;
    cursor: pointer;
    user-select: none;
    white-space: nowrap;
    display: inline-flex;
    align-items: center;
    gap: 5px;
  }
  .btn:hover { background: rgba(255, 255, 255, 0.12); }
  .btn.active {
    background: rgba(59, 130, 246, 0.24);
    border-color: rgba(59, 130, 246, 0.6);
    color: #bfdbfe;
  }
  .btn.win-trigger {
    max-width: 260px;
    font-weight: 600;
    background: rgba(255, 255, 255, 0.08);
  }
  .btn.win-trigger span.lbl {
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .kbd {
    font-size: 10px;
    color: var(--muted);
    background: rgba(255,255,255,0.06);
    border: 1px solid var(--border);
    border-radius: 4px;
    padding: 1px 4px;
  }
  .pill {
    font-size: 11px; color: #93c5fd;
    background: rgba(59, 130, 246, 0.14);
    border: 1px solid rgba(59, 130, 246, 0.32);
    padding: 2px 8px; border-radius: 999px; white-space: nowrap;
  }
  .btn.takeover {
    background: rgba(59, 130, 246, 0.2);
    border-color: rgba(59, 130, 246, 0.55);
    color: #bfdbfe;
    font-weight: 600;
  }
  .btn.return-agent {
    background: rgba(245, 158, 11, 0.22);
    border-color: rgba(245, 158, 11, 0.65);
    color: #fde68a;
    font-weight: 600;
  }
  .zoom-group {
    display: inline-flex;
    align-items: center;
    background: rgba(255, 255, 255, 0.04);
    border: 1px solid var(--border);
    border-radius: 7px;
    overflow: hidden;
  }
  .zoom-group button {
    background: transparent;
    border: none;
    color: var(--text);
    padding: 4px 7px;
    font-size: 11.5px;
    cursor: pointer;
  }
  .zoom-group button:hover { background: rgba(255,255,255,0.1); }
  .zoom-group .zval {
    font-size: 11px;
    color: var(--muted);
    padding: 0 5px;
    min-width: 40px;
    text-align: center;
    font-variant-numeric: tabular-nums;
  }
  .zoom-sens-wrap {
    position: relative;
    display: inline-flex;
    align-items: center;
  }
  .zoom-popover {
    position: absolute;
    top: calc(100% + 8px);
    left: 50%;
    transform: translateX(-50%);
    background: #171e2c;
    border: 1px solid rgba(255, 255, 255, 0.14);
    border-radius: 10px;
    padding: 10px 12px;
    width: 220px;
    box-shadow: 0 16px 40px rgba(0, 0, 0, 0.65);
    display: none;
    flex-direction: column;
    gap: 8px;
    z-index: 40;
  }
  .zoom-popover.open { display: flex; }
  .zoom-pop-row {
    display: flex;
    justify-content: space-between;
    align-items: center;
    font-size: 11.5px;
    color: var(--text);
  }
  .zoom-popover input[type="range"] {
    width: 100%;
    accent-color: var(--accent);
    cursor: pointer;
  }
  .zoom-presets {
    display: flex;
    gap: 4px;
  }
  .zoom-presets button {
    flex: 1;
    background: rgba(255,255,255,0.06);
    border: 1px solid var(--border);
    border-radius: 6px;
    color: var(--muted);
    font-size: 11px;
    padding: 3px 0;
    cursor: pointer;
  }
  .zoom-presets button.active {
    background: rgba(59,130,246,0.25);
    border-color: rgba(59,130,246,0.6);
    color: #fff;
  }
  .navbar {
    display: none;
    align-items: center;
    gap: 6px;
    padding: 6px 12px;
    background: #101520;
    border-bottom: 1px solid var(--border);
  }
  .navbar.visible { display: flex; }
  .url-input {
    flex: 1;
    background: rgba(255, 255, 255, 0.05);
    border: 1px solid var(--border);
    border-radius: 7px;
    color: var(--text);
    padding: 5px 10px;
    font-size: 12px;
    outline: none;
  }
  .url-input:focus { border-color: rgba(59, 130, 246, 0.6); }
  .meta { color: var(--muted); font-variant-numeric: tabular-nums; font-size: 11.5px; }

  /* Viewport & Zoomable Stage */
  main {
    flex: 1;
    position: relative;
    overflow: auto;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 12px;
    background: radial-gradient(circle at 50% 0%, rgba(59, 130, 246, 0.07), transparent 60%), var(--bg);
  }
  main.zoomed {
    align-items: flex-start;
    justify-content: flex-start;
  }
  .stage {
    position: relative;
    border-radius: 10px;
    overflow: hidden;
    border: 1px solid var(--border);
    box-shadow: 0 24px 64px rgba(0, 0, 0, 0.55);
    background: #000;
    outline: none;
    flex-shrink: 0;
  }
  .stage.controlling {
    border-color: rgba(245, 158, 11, 0.7);
    box-shadow: 0 0 0 1px rgba(245, 158, 11, 0.4), 0 24px 64px rgba(0, 0, 0, 0.55);
  }
  #screen {
    display: block;
    user-select: none;
    cursor: default;
  }

  /* Visual Window Switcher Overlay (Carousel / Gallery / List) */
  .picker-backdrop {
    position: fixed;
    inset: 0;
    background: rgba(7, 10, 16, 0.82);
    backdrop-filter: blur(14px);
    -webkit-backdrop-filter: blur(14px);
    z-index: 50;
    display: none;
    flex-direction: column;
    padding: 18px 22px;
    gap: 14px;
  }
  .picker-backdrop.open { display: flex; }
  .picker-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
  }
  .picker-title { font-size: 15px; font-weight: 600; display: flex; align-items: center; gap: 10px; }
  .picker-controls { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .picker-search {
    background: rgba(255, 255, 255, 0.07);
    border: 1px solid var(--border);
    border-radius: 8px;
    color: var(--text);
    padding: 5px 10px;
    font-size: 12.5px;
    width: 210px;
    outline: none;
  }
  .picker-search:focus { border-color: rgba(59, 130, 246, 0.7); }
  .seg {
    display: inline-flex;
    background: rgba(255,255,255,0.05);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 2px;
    gap: 2px;
  }
  .seg button {
    background: transparent;
    border: none;
    color: var(--muted);
    padding: 4px 10px;
    border-radius: 6px;
    font-size: 12px;
    cursor: pointer;
  }
  .seg button.active {
    background: rgba(59, 130, 246, 0.28);
    color: #fff;
    font-weight: 600;
  }
  .picker-body {
    flex: 1;
    min-height: 0;
    overflow: hidden;
    display: flex;
    flex-direction: column;
  }
  .picker-hint {
    font-size: 11.5px;
    color: var(--muted);
    display: flex;
    gap: 14px;
    flex-wrap: wrap;
  }

  /* Carousel View */
  .view-carousel {
    display: flex;
    align-items: center;
    gap: 18px;
    overflow-x: auto;
    overflow-y: hidden;
    padding: 24px 36px;
    height: 100%;
    scroll-behavior: smooth;
  }
  .carousel-card {
    flex: 0 0 320px;
    background: var(--card);
    border: 2px solid var(--border);
    border-radius: 14px;
    overflow: hidden;
    cursor: pointer;
    transition: transform 0.14s ease, border-color 0.14s ease, box-shadow 0.14s ease;
    display: flex;
    flex-direction: column;
  }
  .carousel-card:hover { transform: translateY(-4px); border-color: rgba(255,255,255,0.25); }
  .carousel-card.selected {
    transform: scale(1.05);
    border-color: var(--accent);
    box-shadow: 0 0 0 3px rgba(59, 130, 246, 0.35), 0 20px 50px rgba(0, 0, 0, 0.65);
  }
  .thumb-box {
    width: 100%;
    aspect-ratio: 16 / 10;
    background: #0a0d12;
    display: flex;
    align-items: center;
    justify-content: center;
    overflow: hidden;
    position: relative;
  }
  .thumb-box img {
    width: 100%;
    height: 100%;
    object-fit: contain;
    display: block;
  }
  .card-meta {
    padding: 10px 12px;
    display: flex;
    flex-direction: column;
    gap: 3px;
  }
  .card-app {
    font-size: 12.5px;
    font-weight: 600;
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 6px;
  }
  .card-title {
    font-size: 11.5px;
    color: var(--muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .badge-live {
    font-size: 10px;
    color: #86efac;
    background: rgba(34, 197, 94, 0.16);
    border: 1px solid rgba(34, 197, 94, 0.4);
    padding: 1px 6px;
    border-radius: 999px;
  }

  /* Gallery Grid View */
  .view-gallery {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(230px, 1fr));
    gap: 14px;
    overflow-y: auto;
    padding: 8px 4px 16px;
    align-content: start;
    height: 100%;
  }
  .gallery-card {
    background: var(--card);
    border: 2px solid var(--border);
    border-radius: 12px;
    overflow: hidden;
    cursor: pointer;
    transition: transform 0.12s ease, border-color 0.12s ease;
  }
  .gallery-card:hover { border-color: rgba(255,255,255,0.25); }
  .gallery-card.selected {
    border-color: var(--accent);
    box-shadow: 0 0 0 2px rgba(59, 130, 246, 0.35);
    transform: translateY(-2px);
  }

  /* List + Large Preview Split View */
  .view-list-wrap {
    display: grid;
    grid-template-columns: minmax(280px, 420px) 1fr;
    gap: 16px;
    height: 100%;
    min-height: 0;
  }
  .view-list {
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 6px;
    padding-right: 4px;
  }
  .list-row {
    display: flex;
    align-items: center;
    gap: 10px;
    padding: 7px 10px;
    background: var(--card);
    border: 1.5px solid var(--border);
    border-radius: 10px;
    cursor: pointer;
  }
  .list-row.selected {
    border-color: var(--accent);
    background: rgba(59, 130, 246, 0.16);
  }
  .list-thumb {
    width: 68px;
    height: 44px;
    border-radius: 6px;
    background: #0a0d12;
    object-fit: contain;
    flex-shrink: 0;
    border: 1px solid var(--border);
  }
  .list-preview {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 12px;
    display: flex;
    flex-direction: column;
    overflow: hidden;
    min-height: 0;
  }
  .list-preview-img-wrap {
    flex: 1;
    display: flex;
    align-items: center;
    justify-content: center;
    background: #090c11;
    padding: 14px;
    min-height: 0;
  }
  .list-preview-img-wrap img {
    max-width: 100%;
    max-height: 100%;
    object-fit: contain;
    border-radius: 8px;
  }

  .toast {
    position: fixed;
    bottom: 14px;
    right: 14px;
    max-width: 460px;
    background: #172030;
    border: 1px solid rgba(34, 197, 94, 0.45);
    border-radius: 10px;
    padding: 10px 12px;
    font-size: 12px;
    box-shadow: 0 16px 40px rgba(0,0,0,0.6);
    display: none;
    z-index: 60;
  }
  .toast.visible { display: block; }
  .toast-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; font-weight: 600; color: #86efac; }
  .toast pre {
    white-space: pre-wrap;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 11px;
    color: #cbd5e1;
    max-height: 150px;
    overflow: auto;
    background: rgba(0,0,0,0.3);
    padding: 6px 8px;
    border-radius: 6px;
  }
</style>
</head>
<body>
  <header>
    <div class="left">
      <span class="dot" id="dot"></span>
      <button class="btn win-trigger" id="btn-open-picker" title="Open visual window switcher (⌘K or \\)">
        <span>⊞</span>
        <span class="lbl" id="current-win-label">Windows</span>
        <span class="kbd">⌘K</span>
      </button>
      <span class="pill" id="mode-pill">H.264 · 120Hz</span>
    </div>
    <div class="center">
      <div class="zoom-sens-wrap">
        <div class="zoom-group" title="Smooth trackpad pinch / ⌘+Scroll zoom — controls stay 100% accurate">
          <button id="btn-zoom-out">−</button>
          <span class="zval" id="zoom-val">Fit</span>
          <button id="btn-zoom-in">+</button>
          <button id="btn-zoom-fit">Fit</button>
          <button id="btn-zoom-100">100%</button>
          <button id="btn-zoom-sens" title="Adjust pinch/zoom sensitivity">⚙</button>
        </div>
        <div class="zoom-popover" id="zoom-popover">
          <div class="zoom-pop-row">
            <span>Zoom Sensitivity</span>
            <span class="meta" id="sens-label">1.0×</span>
          </div>
          <input type="range" id="sens-slider" min="0.2" max="2.5" step="0.1" value="1.0" />
          <div class="zoom-presets" id="sens-presets">
            <button data-s="0.4">Gentle</button>
            <button data-s="1.0">Normal</button>
            <button data-s="1.8">Fast</button>
          </div>
        </div>
      </div>
    </div>
    <div class="right">
      <button class="btn" id="btn-ctrl-mode" title="BG = 100% silent background (AX/CDP); Full = universal HID for non-AX WebGL/canvas apps">Mode: BG</button>
      <button class="btn takeover" id="btn-takeover">Take Over</button>
      <button class="btn return-agent" id="btn-return" style="display:none;">Return to Agent</button>
      <span class="meta" id="fb-pill"></span>
      <span class="meta" id="rec-count"></span>
      <span class="meta" id="status">LIVE</span>
      <span class="meta" id="fps">-- fps</span>
    </div>
  </header>

  <div class="navbar" id="navbar">
    <button class="btn" id="btn-back" title="Back">←</button>
    <button class="btn" id="btn-fwd" title="Forward">→</button>
    <button class="btn" id="btn-reload" title="Reload">↻</button>
    <input class="url-input" id="url-input" placeholder="Enter URL and press Enter..." />
  </div>

  <main id="viewport">
    <div class="stage" id="stage" tabindex="0">
      <canvas id="screen" width="1280" height="800"></canvas>
    </div>
  </main>

  <!-- Visual Window Switcher (Carousel / Gallery / List) -->
  <div class="picker-backdrop" id="picker" tabindex="-1">
    <div class="picker-top">
      <div class="picker-title">
        <span>Switch Window</span>
        <span class="meta" id="picker-count"></span>
      </div>
      <div class="picker-controls">
        <input class="picker-search" id="picker-search" placeholder="Filter apps... (/)" />
        <div class="seg" id="view-seg">
          <button data-view="carousel" class="active">1 Carousel</button>
          <button data-view="gallery">2 Gallery</button>
          <button data-view="list">3 List</button>
        </div>
        <button class="btn" id="btn-picker-refresh">↻ Refresh</button>
        <button class="btn" id="btn-picker-close">Esc ✕</button>
      </div>
    </div>
    <div class="picker-body" id="picker-body"></div>
    <div class="picker-hint">
      <span><span class="kbd">←</span> <span class="kbd">→</span> <span class="kbd">↑</span> <span class="kbd">↓</span> Select</span>
      <span><span class="kbd">Enter</span> Switch</span>
      <span><span class="kbd">1</span> Carousel · <span class="kbd">2</span> Gallery · <span class="kbd">3</span> List</span>
      <span><span class="kbd">/</span> Search</span>
      <span><span class="kbd">Esc</span> Close</span>
    </div>
  </div>

  <div class="toast" id="toast">
    <div class="toast-head">
      <span id="toast-title">Returned to Agent</span>
      <button class="btn" id="toast-close">✕</button>
    </div>
    <pre id="toast-body"></pre>
  </div>

  <script>
    const viewport = document.getElementById('viewport');
    const stage = document.getElementById('stage');
    const canvas = document.getElementById('screen');
    const ctx = canvas.getContext('2d', { alpha: false, desynchronized: true });
    const dot = document.getElementById('dot');
    const currentWinLabel = document.getElementById('current-win-label');
    const btnCtrlMode = document.getElementById('btn-ctrl-mode');
    const fbPill = document.getElementById('fb-pill');
    const btnTakeover = document.getElementById('btn-takeover');
    const btnReturn = document.getElementById('btn-return');
    let controlMode = 'bg';

    btnCtrlMode.addEventListener('click', async () => {
      controlMode = controlMode === 'bg' ? 'full' : 'bg';
      btnCtrlMode.textContent = controlMode === 'full' ? 'Mode: Full' : 'Mode: BG';
      btnCtrlMode.classList.toggle('active', controlMode === 'full');
      try {
        await fetch('/api/control-mode', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ mode: controlMode }),
        });
      } catch (_) {}
    });
    const recCount = document.getElementById('rec-count');
    const navbar = document.getElementById('navbar');
    const urlInput = document.getElementById('url-input');
    const zoomVal = document.getElementById('zoom-val');
    const fpsEl = document.getElementById('fps');
    const toast = document.getElementById('toast');
    const toastTitle = document.getElementById('toast-title');
    const toastBody = document.getElementById('toast-body');

    const picker = document.getElementById('picker');
    const pickerBody = document.getElementById('picker-body');
    const pickerSearch = document.getElementById('picker-search');
    const pickerCount = document.getElementById('picker-count');
    const viewSeg = document.getElementById('view-seg');

    let ws = null;
    let decoder = null;
    let decoderReady = false;
    let gotKey = false;
    let takeoverActive = false;
    let lastUrl = '';
    let renderFrames = 0;
    let jpegBusy = false;
    let pendingJpeg = null;

    // Zoom & Viewport Layout state (silky exponential pinch + cursor-anchored zoom)
    let zoomMode = 'fit'; // 'fit' or 'manual'
    let zoomScale = 1.0;  // multiplier on logical base size
    let zoomSens = Math.max(0.2, Math.min(2.5, parseFloat(localStorage.getItem('cua_zoom_sens') || '1.0') || 1.0));
    let spacePanning = false;
    const zoomPopover = document.getElementById('zoom-popover');
    const sensSlider = document.getElementById('sens-slider');
    const sensLabel = document.getElementById('sens-label');
    const sensPresets = document.getElementById('sens-presets');

    function syncSensUI() {
      sensSlider.value = zoomSens.toFixed(1);
      sensLabel.textContent = `${zoomSens.toFixed(1)}×`;
      for (const b of sensPresets.querySelectorAll('button')) {
        b.classList.toggle('active', Math.abs(parseFloat(b.dataset.s) - zoomSens) < 0.08);
      }
    }
    syncSensUI();

    document.getElementById('btn-zoom-sens').addEventListener('click', (e) => {
      e.stopPropagation();
      zoomPopover.classList.toggle('open');
    });
    window.addEventListener('click', (e) => {
      if (!zoomPopover.contains(e.target) && e.target.id !== 'btn-zoom-sens') {
        zoomPopover.classList.remove('open');
      }
    });
    sensSlider.addEventListener('input', () => {
      zoomSens = Math.max(0.2, Math.min(2.5, parseFloat(sensSlider.value) || 1.0));
      localStorage.setItem('cua_zoom_sens', zoomSens.toFixed(2));
      syncSensUI();
    });
    sensPresets.addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-s]');
      if (!btn) return;
      zoomSens = parseFloat(btn.dataset.s);
      localStorage.setItem('cua_zoom_sens', zoomSens.toFixed(2));
      syncSensUI();
    });

    // Window Picker state
    let pickerOpen = false;
    let pickerView = localStorage.getItem('cua_picker_view') || 'carousel';
    let allWindows = [];
    let filteredWindows = [];
    let selectedIdx = 0;
    let currentWinId = '';
    let thumbBust = 0;

    setInterval(() => {
      fpsEl.textContent = `${renderFrames} fps`;
      renderFrames = 0;
    }, 1000);

    // ---------------------------------------------------------
    // Responsive Zoom & Pixel-Accurate Layout
    // ---------------------------------------------------------
    function logicalBaseSize() {
      const cw = canvas.width || 1280;
      const ch = canvas.height || 800;
      return cw > 1400 ? { w: cw / 2, h: ch / 2 } : { w: cw, h: ch };
    }

    function currentEffectiveScale() {
      const base = logicalBaseSize();
      const curW = parseFloat(canvas.style.width) || canvas.getBoundingClientRect().width || base.w;
      return curW / base.w;
    }

    function applyCanvasSize() {
      const vw = Math.max(120, viewport.clientWidth - 24);
      const vh = Math.max(120, viewport.clientHeight - 24);
      const cw = canvas.width || 1280;
      const ch = canvas.height || 800;
      if (zoomMode === 'fit') {
        const s = Math.min(vw / cw, vh / ch);
        canvas.style.width = Math.round(cw * s) + 'px';
        canvas.style.height = Math.round(ch * s) + 'px';
        viewport.classList.remove('zoomed');
        zoomVal.textContent = 'Fit';
      } else {
        const base = logicalBaseSize();
        const dw = Math.max(160, Math.round(base.w * zoomScale));
        const dh = Math.max(120, Math.round(base.h * zoomScale));
        canvas.style.width = dw + 'px';
        canvas.style.height = dh + 'px';
        viewport.classList.toggle('zoomed', dw > vw || dh > vh);
        zoomVal.textContent = Math.round(zoomScale * 100) + '%';
      }
    }

    new ResizeObserver(applyCanvasSize).observe(viewport);

    function setZoom(nextScale, anchorClientX = null, anchorClientY = null) {
      const beforeRect = canvas.getBoundingClientRect();
      const relX = (anchorClientX !== null && beforeRect.width > 0)
        ? (anchorClientX - beforeRect.left) / beforeRect.width : 0.5;
      const relY = (anchorClientY !== null && beforeRect.height > 0)
        ? (anchorClientY - beforeRect.top) / beforeRect.height : 0.5;

      zoomMode = 'manual';
      zoomScale = Math.max(0.25, Math.min(4.0, nextScale));
      applyCanvasSize();

      if (anchorClientX !== null && anchorClientY !== null) {
        const afterRect = canvas.getBoundingClientRect();
        const vpRect = viewport.getBoundingClientRect();
        const targetOffsetX = relX * afterRect.width - (anchorClientX - vpRect.left);
        const targetOffsetY = relY * afterRect.height - (anchorClientY - vpRect.top);
        viewport.scrollLeft = Math.max(0, targetOffsetX + 12);
        viewport.scrollTop = Math.max(0, targetOffsetY + 12);
      }
    }

    function buttonStepFactor() {
      return 1.0 + 0.12 * zoomSens;
    }

    document.getElementById('btn-zoom-in').addEventListener('click', () => {
      const cur = zoomMode === 'fit' ? currentEffectiveScale() : zoomScale;
      setZoom(cur * buttonStepFactor());
    });
    document.getElementById('btn-zoom-out').addEventListener('click', () => {
      const cur = zoomMode === 'fit' ? currentEffectiveScale() : zoomScale;
      setZoom(cur / buttonStepFactor());
    });
    document.getElementById('btn-zoom-fit').addEventListener('click', () => {
      zoomMode = 'fit';
      applyCanvasSize();
    });
    document.getElementById('btn-zoom-100').addEventListener('click', () => setZoom(1.0));

    function resizeCanvas(w, h) {
      if (w > 0 && h > 0 && (canvas.width !== w || canvas.height !== h)) {
        canvas.width = w;
        canvas.height = h;
        applyCanvasSize();
      }
    }

    // ---------------------------------------------------------
    // Hardware WebCodecs H.264 + Canvas JPEG Decoder
    // ---------------------------------------------------------
    function setupH264Decoder(cfgBytes) {
      if (!('VideoDecoder' in window)) return;
      const view = new DataView(cfgBytes.buffer, cfgBytes.byteOffset, cfgBytes.byteLength);
      const w = view.getUint16(0, false);
      const h = view.getUint16(2, false);
      const avcc = cfgBytes.slice(8);
      if (avcc.length < 4) return;
      const hex = (b) => b.toString(16).padStart(2, '0');
      const codec = `avc1.${hex(avcc[1])}${hex(avcc[2])}${hex(avcc[3])}`;
      if (decoder) {
        try { decoder.close(); } catch (_) {}
      }
      gotKey = false;
      decoderReady = false;
      decoder = new VideoDecoder({
        output: (frame) => {
          resizeCanvas(frame.displayWidth, frame.displayHeight);
          ctx.drawImage(frame, 0, 0);
          frame.close();
          renderFrames++;
        },
        error: () => { decoderReady = false; gotKey = false; },
      });
      decoder.configure({
        codec,
        codedWidth: w,
        codedHeight: h,
        description: avcc,
        optimizeForLatency: true,
        hardwareAcceleration: 'prefer-hardware',
      });
      decoderReady = true;
    }

    async function drawJpeg(bytes) {
      if (jpegBusy) { pendingJpeg = bytes; return; }
      jpegBusy = true;
      try {
        const bmp = await createImageBitmap(new Blob([bytes], { type: 'image/jpeg' }));
        resizeCanvas(bmp.width, bmp.height);
        ctx.drawImage(bmp, 0, 0);
        bmp.close();
        renderFrames++;
      } catch (_) {}
      jpegBusy = false;
      if (pendingJpeg) {
        const next = pendingJpeg;
        pendingJpeg = null;
        drawJpeg(next);
      }
    }

    function connectWS() {
      const proto = location.protocol === 'https:' ? 'wss' : 'ws';
      ws = new WebSocket(`${proto}://${location.host}/ws`);
      ws.binaryType = 'arraybuffer';
      ws.onmessage = (e) => {
        if (typeof e.data === 'string') {
          try {
            const msg = JSON.parse(e.data);
            if (msg.type === 'cursor' && msg.cursor && !spacePanning) {
              canvas.style.cursor = msg.cursor;
            } else if (msg.type === 'feedback' && msg.method) {
              const map = {
                cdp: 'CDP ✓',
                ax_press: 'AX ✓',
                ax_select_row: 'AX Row ✓',
                ax_select_item: 'AX Item ✓',
                ax_open: 'AX Open ✓',
                ax_confirm: 'AX ✓',
                ax_menu: 'AX Menu ✓',
                ax_focus: 'AX Input ✓',
                ax_text: 'AX Text ✓',
                ax_value: 'AX Text ✓',
                ax_backspace: 'AX Text ✓',
                ax_scrollbar: 'AX Scroll ✓',
                ax_scroll_to_visible: 'AX Scroll ✓',
                hid_full: 'Full HID ✓',
                bg_no_ax: 'Canvas (try Full)',
              };
              fbPill.textContent = map[msg.method] || '';
            }
          } catch (_) {}
          return;
        }
        const bytes = new Uint8Array(e.data);
        if (bytes.length < 2) return;
        const type = bytes[0];
        if (type === 1) {
          setupH264Decoder(bytes.subarray(1));
        } else if (type === 2 || type === 3) {
          if (!decoder || !decoderReady) return;
          const isKey = (type === 2);
          if (!isKey && !gotKey) return;
          if (isKey) gotKey = true;
          const dv = new DataView(bytes.buffer, bytes.byteOffset + 1, 8);
          const tsUs = Number(dv.getBigUint64(0, false));
          try {
            decoder.decode(new EncodedVideoChunk({
              type: isKey ? 'key' : 'delta',
              timestamp: tsUs,
              data: bytes.subarray(9),
            }));
          } catch (_) {
            gotKey = false;
          }
        } else if (type === 4) {
          drawJpeg(bytes.subarray(1));
        }
      };
      ws.onclose = () => setTimeout(connectWS, 500);
    }

    function sendInput(payload) {
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ ...payload, control_mode: controlMode }));
        if (payload.type !== 'move' && !takeoverActive) syncTakeoverUI(true, 1);
      }
    }

    // ---------------------------------------------------------
    // Visual Window Switcher (Carousel / Gallery / List + Keys)
    // ---------------------------------------------------------
    function setPickerView(view) {
      pickerView = view;
      localStorage.setItem('cua_picker_view', view);
      for (const b of viewSeg.querySelectorAll('button')) {
        b.classList.toggle('active', b.dataset.view === view);
      }
      renderPicker();
    }

    viewSeg.addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-view]');
      if (btn) {
        setPickerView(btn.dataset.view);
        picker.focus();
      }
    });

    async function fetchWindows(refreshThumbs = false) {
      if (refreshThumbs) thumbBust = Date.now();
      try {
        const res = await fetch('/api/windows');
        const data = await res.json();
        allWindows = data.windows || [];
        currentWinId = data.current_id || '';
        applyFilter(true);
      } catch (_) {}
    }

    function applyFilter(preserveCurrent = false) {
      const q = (pickerSearch.value || '').trim().toLowerCase();
      filteredWindows = q
        ? allWindows.filter(w => (`${w.app} ${w.title}`).toLowerCase().includes(q))
        : allWindows.slice();
      pickerCount.textContent = `${filteredWindows.length} windows`;
      if (preserveCurrent) {
        const idx = filteredWindows.findIndex(w => w.id === currentWinId);
        selectedIdx = idx >= 0 ? idx : 0;
      } else {
        selectedIdx = Math.max(0, Math.min(selectedIdx, filteredWindows.length - 1));
      }
      renderPicker();
    }

    function thumbSrc(w) {
      return thumbBust ? `${w.thumb_url}&r=${thumbBust}` : w.thumb_url;
    }

    function selectWindow(w) {
      if (!w) return;
      closePicker();
      if (w.mode === 'ego') {
        fetch(`/api/target?mode=ego&space=${w.space}&page=${encodeURIComponent(w.page)}&app=${encodeURIComponent(w.title || w.app)}`);
      } else {
        fetch(`/api/target?mode=cua&pid=${w.pid}&window_id=${w.window_id}&app=${encodeURIComponent(w.app)}`);
      }
      currentWinId = w.id;
      currentWinLabel.textContent = w.app;
      pollStatus();
      stage.focus();
    }

    function renderPicker() {
      pickerBody.innerHTML = '';
      if (filteredWindows.length === 0) {
        pickerBody.innerHTML = '<div style="padding:40px;color:var(--muted);text-align:center;">No matching windows</div>';
        return;
      }
      if (pickerView === 'carousel') {
        const strip = document.createElement('div');
        strip.className = 'view-carousel';
        filteredWindows.forEach((w, idx) => {
          const card = document.createElement('div');
          card.className = 'carousel-card' + (idx === selectedIdx ? ' selected' : '');
          card.dataset.idx = idx;
          card.innerHTML = `
            <div class="thumb-box"><img loading="lazy" src="${thumbSrc(w)}" alt="${w.app}" /></div>
            <div class="card-meta">
              <div class="card-app">
                <span>${escapeHtml(w.app)}</span>
                ${w.id === currentWinId ? '<span class="badge-live">ACTIVE</span>' : `<span class="meta">${w.width}×${w.height}</span>`}
              </div>
              <div class="card-title">${escapeHtml(w.title)}</div>
            </div>
          `;
          card.addEventListener('mouseenter', () => updateSelection(idx, false));
          card.addEventListener('click', () => selectWindow(w));
          strip.appendChild(card);
        });
        pickerBody.appendChild(strip);
      } else if (pickerView === 'gallery') {
        const grid = document.createElement('div');
        grid.className = 'view-gallery';
        grid.id = 'gallery-grid';
        filteredWindows.forEach((w, idx) => {
          const card = document.createElement('div');
          card.className = 'gallery-card' + (idx === selectedIdx ? ' selected' : '');
          card.dataset.idx = idx;
          card.innerHTML = `
            <div class="thumb-box"><img loading="lazy" src="${thumbSrc(w)}" alt="${w.app}" /></div>
            <div class="card-meta">
              <div class="card-app">
                <span>${escapeHtml(w.app)}</span>
                ${w.id === currentWinId ? '<span class="badge-live">ACTIVE</span>' : ''}
              </div>
              <div class="card-title">${escapeHtml(w.title)}</div>
            </div>
          `;
          card.addEventListener('mouseenter', () => updateSelection(idx, false));
          card.addEventListener('click', () => selectWindow(w));
          grid.appendChild(card);
        });
        pickerBody.appendChild(grid);
      } else {
        const wrap = document.createElement('div');
        wrap.className = 'view-list-wrap';
        const list = document.createElement('div');
        list.className = 'view-list';
        filteredWindows.forEach((w, idx) => {
          const row = document.createElement('div');
          row.className = 'list-row' + (idx === selectedIdx ? ' selected' : '');
          row.dataset.idx = idx;
          row.innerHTML = `
            <img class="list-thumb" loading="lazy" src="${thumbSrc(w)}" alt="${w.app}" />
            <div style="min-width:0;flex:1;">
              <div class="card-app"><span>${escapeHtml(w.app)}</span>${w.id === currentWinId ? '<span class="badge-live">ACTIVE</span>' : ''}</div>
              <div class="card-title">${escapeHtml(w.title)} · ${w.width}×${w.height}</div>
            </div>
          `;
          row.addEventListener('mouseenter', () => updateSelection(idx, false));
          row.addEventListener('click', () => selectWindow(w));
          list.appendChild(row);
        });
        const cur = filteredWindows[selectedIdx] || filteredWindows[0];
        const preview = document.createElement('div');
        preview.className = 'list-preview';
        preview.innerHTML = `
          <div class="list-preview-img-wrap"><img id="list-preview-img" src="${thumbSrc(cur)}" alt="${cur.app}" /></div>
          <div class="card-meta">
            <div class="card-app"><span id="list-preview-app">${escapeHtml(cur.app)}</span><span class="meta" id="list-preview-dim">${cur.width}×${cur.height}</span></div>
            <div class="card-title" id="list-preview-title">${escapeHtml(cur.title)}</div>
          </div>
        `;
        wrap.appendChild(list);
        wrap.appendChild(preview);
        pickerBody.appendChild(wrap);
      }
      scrollSelectedIntoView();
    }

    function escapeHtml(s) {
      return String(s || '').replace(/[&<>"']/g, c => ({ '&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;' }[c]));
    }

    function scrollSelectedIntoView() {
      const el = pickerBody.querySelector(`[data-idx="${selectedIdx}"]`);
      if (el) el.scrollIntoView({ block: 'nearest', inline: 'center', behavior: 'smooth' });
    }

    function updateSelection(nextIdx, doScroll = true) {
      if (filteredWindows.length === 0) return;
      selectedIdx = (nextIdx + filteredWindows.length) % filteredWindows.length;
      for (const el of pickerBody.querySelectorAll('[data-idx]')) {
        el.classList.toggle('selected', Number(el.dataset.idx) === selectedIdx);
      }
      if (pickerView === 'list') {
        const w = filteredWindows[selectedIdx];
        const imgEl = document.getElementById('list-preview-img');
        if (imgEl && w) {
          imgEl.src = thumbSrc(w);
          document.getElementById('list-preview-app').textContent = w.app;
          document.getElementById('list-preview-title').textContent = w.title;
          document.getElementById('list-preview-dim').textContent = `${w.width}×${w.height}`;
        }
      }
      if (doScroll) scrollSelectedIntoView();
    }

    function galleryCols() {
      const grid = document.getElementById('gallery-grid');
      if (!grid) return 3;
      const cards = grid.querySelectorAll('.gallery-card');
      if (cards.length < 2) return 1;
      const top0 = cards[0].offsetTop;
      let cols = 0;
      for (const c of cards) {
        if (c.offsetTop === top0) cols++;
        else break;
      }
      return Math.max(1, cols);
    }

    function openPicker() {
      pickerOpen = true;
      picker.classList.add('open');
      pickerSearch.value = '';
      setPickerView(pickerView);
      fetchWindows(false);
      picker.focus();
    }

    function closePicker() {
      pickerOpen = false;
      picker.classList.remove('open');
      stage.focus();
    }

    document.getElementById('btn-open-picker').addEventListener('click', openPicker);
    document.getElementById('btn-picker-close').addEventListener('click', closePicker);
    document.getElementById('btn-picker-refresh').addEventListener('click', () => fetchWindows(true));
    pickerSearch.addEventListener('input', () => applyFilter(false));

    // Global hotkeys for Window Switcher & Arrow Navigation
    window.addEventListener('keydown', (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
        e.preventDefault();
        pickerOpen ? closePicker() : openPicker();
        return;
      }
      if (!pickerOpen) return;

      const inSearch = (document.activeElement === pickerSearch);
      if (e.key === 'Escape') {
        e.preventDefault();
        if (inSearch && pickerSearch.value) {
          pickerSearch.value = '';
          applyFilter(false);
          picker.focus();
        } else {
          closePicker();
        }
        return;
      }
      if (e.key === 'Enter') {
        e.preventDefault();
        selectWindow(filteredWindows[selectedIdx]);
        return;
      }
      if (!inSearch) {
        if (e.key === '/') { e.preventDefault(); pickerSearch.focus(); return; }
        if (e.key === '1') { e.preventDefault(); setPickerView('carousel'); return; }
        if (e.key === '2') { e.preventDefault(); setPickerView('gallery'); return; }
        if (e.key === '3') { e.preventDefault(); setPickerView('list'); return; }
      }
      if (e.key === 'ArrowRight') {
        if (inSearch) return;
        e.preventDefault();
        updateSelection(selectedIdx + 1);
      } else if (e.key === 'ArrowLeft') {
        if (inSearch) return;
        e.preventDefault();
        updateSelection(selectedIdx - 1);
      } else if (e.key === 'ArrowDown') {
        e.preventDefault();
        const step = pickerView === 'gallery' ? galleryCols() : 1;
        updateSelection(selectedIdx + step);
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        const step = pickerView === 'gallery' ? galleryCols() : 1;
        updateSelection(selectedIdx - step);
      }
    });

    // ---------------------------------------------------------
    // Take Over / Return to Agent
    // ---------------------------------------------------------
    function syncTakeoverUI(active, count) {
      takeoverActive = active;
      btnTakeover.style.display = active ? 'none' : 'inline-block';
      btnReturn.style.display = active ? 'inline-block' : 'none';
      stage.classList.toggle('controlling', active);
      dot.classList.toggle('recording', active);
      recCount.textContent = active ? `● Recording (${count || 0})` : '';
    }

    async function startTakeover() {
      await fetch('/api/takeover/start', { method: 'POST' });
      syncTakeoverUI(true, 0);
      stage.focus();
    }

    async function returnToAgent() {
      const res = await fetch('/api/takeover/return', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ note: '' }),
      });
      const data = await res.json();
      syncTakeoverUI(false, 0);
      if (data.ok && data.handoff) {
        const h = data.handoff;
        let copied = false;
        try { await navigator.clipboard.writeText(h.prompt); copied = true; } catch (_) {}
        const autoMsg = h.notified_waiting_agents > 0
          ? `Sent directly to ${h.notified_waiting_agents} waiting agent(s)!`
          : (copied ? 'Handoff prompt copied (⌘V in chat)' : 'Saved to ~/.cua-driver/last-handoff.json');
        toastTitle.textContent = `Returned to Agent · ${autoMsg}`;
        toastBody.textContent = h.prompt;
        toast.classList.add('visible');
      }
    }

    btnTakeover.addEventListener('click', startTakeover);
    btnReturn.addEventListener('click', returnToAgent);
    document.getElementById('toast-close').addEventListener('click', () => toast.classList.remove('visible'));

    // ---------------------------------------------------------
    // Pixel-Accurate Pointer, Zoom, Pan & Keyboard Input
    // ---------------------------------------------------------
    function normCoords(e) {
      const rect = canvas.getBoundingClientRect();
      return {
        nx: Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width)),
        ny: Math.max(0, Math.min(1, (e.clientY - rect.top) / rect.height)),
      };
    }

    let isDown = false;
    let downX = 0, downY = 0, didDrag = false, downBtn = 0;
    let panStartX = 0, panStartY = 0, panScrollL = 0, panScrollT = 0;
    let lastMoveTs = 0;

    canvas.addEventListener('pointerdown', (e) => {
      if (pickerOpen) return;
      stage.focus();
      isDown = true;
      didDrag = false;
      downX = e.clientX;
      downY = e.clientY;
      downBtn = e.button;
      if (spacePanning || e.button === 1) {
        panStartX = e.clientX;
        panStartY = e.clientY;
        panScrollL = viewport.scrollLeft;
        panScrollT = viewport.scrollTop;
        canvas.style.cursor = 'grabbing';
        e.preventDefault();
      }
    });

    canvas.addEventListener('pointermove', (e) => {
      if (pickerOpen) return;
      if (isDown && (spacePanning || downBtn === 1)) {
        viewport.scrollLeft = panScrollL - (e.clientX - panStartX);
        viewport.scrollTop = panScrollT - (e.clientY - panStartY);
        return;
      }
      const now = performance.now();
      const { nx, ny } = normCoords(e);
      if (isDown && downBtn === 0) {
        if (!didDrag && Math.hypot(e.clientX - downX, e.clientY - downY) >= 4) {
          didDrag = true;
          const start = normCoords({ clientX: downX, clientY: downY });
          sendInput({ type: 'down', nx: start.nx, ny: start.ny, button: 0 });
        }
        if (didDrag && now - lastMoveTs >= 12) {
          lastMoveTs = now;
          sendInput({ type: 'drag', nx, ny });
        }
        return;
      }
      if (now - lastMoveTs >= 24) {
        lastMoveTs = now;
        sendInput({ type: 'move', nx, ny });
      }
    });

    canvas.addEventListener('pointerup', (e) => {
      if (!isDown) return;
      isDown = false;
      if (spacePanning || downBtn === 1) {
        canvas.style.cursor = spacePanning ? 'grab' : 'default';
        return;
      }
      const { nx, ny } = normCoords(e);
      if (didDrag) {
        sendInput({ type: 'up', nx, ny, button: downBtn });
      } else {
        sendInput({ type: 'click', nx, ny, button: e.button });
      }
    });

    canvas.addEventListener('dblclick', (e) => {
      if (pickerOpen || spacePanning) return;
      const { nx, ny } = normCoords(e);
      sendInput({ type: 'dblclick', nx, ny, button: e.button });
    });

    canvas.addEventListener('contextmenu', (e) => e.preventDefault());

    // Silky proportional trackpad pinch / ⌘+Scroll zoom (cursor-anchored); normal wheel scrolls target app!
    let wheelRaf = null;
    let wheelDx = 0, wheelDy = 0, wheelNx = 0.5, wheelNy = 0.5;
    let pinchRaf = null;
    let pinchAccum = 0, pinchX = null, pinchY = null;

    canvas.addEventListener('wheel', (e) => {
      if (pickerOpen) return;
      e.preventDefault();
      if (e.ctrlKey || e.metaKey) {
        // Normalize pixel/line delta and clamp spikes so gentle trackpad pinches glide smoothly
        const rawDy = e.deltaMode === 1 ? e.deltaY * 16 : e.deltaY;
        const clamped = Math.max(-35, Math.min(35, rawDy));
        pinchAccum += clamped;
        pinchX = e.clientX;
        pinchY = e.clientY;
        if (!pinchRaf) {
          pinchRaf = requestAnimationFrame(() => {
            const cur = zoomMode === 'fit' ? currentEffectiveScale() : zoomScale;
            // Base 0.0042 exp slope -> gentle silky Figma-like feel at 1.0x, scalable 0.2x..2.5x
            const factor = Math.exp(-pinchAccum * 0.0042 * zoomSens);
            setZoom(cur * factor, pinchX, pinchY);
            pinchAccum = 0;
            pinchRaf = null;
          });
        }
        return;
      }
      const { nx, ny } = normCoords(e);
      wheelNx = nx; wheelNy = ny;
      wheelDx += e.deltaX;
      wheelDy += e.deltaY;
      if (!wheelRaf) {
        wheelRaf = requestAnimationFrame(() => {
          sendInput({ type: 'wheel', nx: wheelNx, ny: wheelNy, dx: wheelDx, dy: wheelDy });
          wheelDx = 0; wheelDy = 0; wheelRaf = null;
        });
      }
    }, { passive: false });

    stage.addEventListener('keydown', (e) => {
      if (pickerOpen) return;
      if (e.code === 'Space' && e.altKey) {
        spacePanning = true;
        canvas.style.cursor = 'grab';
        e.preventDefault();
        return;
      }
      if ((e.metaKey || e.ctrlKey) && (e.key === '=' || e.key === '+')) {
        e.preventDefault();
        const cur = zoomMode === 'fit' ? currentEffectiveScale() : zoomScale;
        setZoom(cur * buttonStepFactor());
        return;
      }
      if ((e.metaKey || e.ctrlKey) && e.key === '-') {
        e.preventDefault();
        const cur = zoomMode === 'fit' ? currentEffectiveScale() : zoomScale;
        setZoom(cur / buttonStepFactor());
        return;
      }
      if ((e.metaKey || e.ctrlKey) && e.key === '0') {
        e.preventDefault();
        zoomMode = 'fit';
        applyCanvasSize();
        return;
      }
      if (['Shift', 'Control', 'Alt', 'Meta'].includes(e.key)) return;
      e.preventDefault();
      sendInput({
        type: 'key',
        key: e.key,
        ctrl: e.ctrlKey,
        meta: e.metaKey,
        alt: e.altKey,
        shift: e.shiftKey,
      });
    });

    stage.addEventListener('keyup', (e) => {
      if (e.code === 'Space' || e.key === 'Alt') {
        spacePanning = false;
        canvas.style.cursor = 'default';
      }
    });

    document.getElementById('btn-back').addEventListener('click', () => sendInput({ type: 'back' }));
    document.getElementById('btn-fwd').addEventListener('click', () => sendInput({ type: 'forward' }));
    document.getElementById('btn-reload').addEventListener('click', () => sendInput({ type: 'reload' }));
    urlInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        sendInput({ type: 'goto', url: urlInput.value });
        urlInput.blur();
      }
    });

    async function pollStatus() {
      try {
        const res = await fetch('/api/status');
        const data = await res.json();
        currentWinLabel.textContent = data.app_name || 'Windows';
        document.getElementById('mode-pill').textContent =
          data.mode === 'ego' ? 'ego-browser · WS Canvas' : 'ScreenCaptureKit · H.264 120Hz';
        document.getElementById('status').textContent = data.error ? `WAIT: ${data.error}` : 'LIVE';
        navbar.classList.toggle('visible', data.mode === 'ego');
        syncTakeoverUI(!!data.takeover_active, data.recorded_count || 0);
        if (data.url && data.url !== lastUrl && document.activeElement !== urlInput) {
          lastUrl = data.url;
          urlInput.value = data.url;
        }
      } catch (_) {}
    }

    connectWS();
    pollStatus();
    setInterval(pollStatus, 1000);
  </script>
</body>
</html>
"""


def make_handler(hub: LiveHub):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            return

        def _send_json(self, obj: dict, status: int = 200) -> None:
            body = json.dumps(obj).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _handle_websocket(self) -> None:
            key = self.headers.get("Sec-WebSocket-Key")
            if not key:
                self.send_response(400)
                self.end_headers()
                return
            accept = base64.b64encode(hashlib.sha1((key + WS_MAGIC).encode("utf-8")).digest()).decode("ascii")
            resp = (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
            ).encode("ascii")
            self.connection.sendall(resp)
            self.close_connection = True

            ws = WebSocketClient(self.connection)
            hub.add_ws_client(ws)
            try:
                while hub.running and not ws.closed:
                    msg = ws.read_message()
                    if msg is None:
                        break
                    opcode, payload = msg
                    if opcode == 0x8:
                        break
                    elif opcode == 0x9:
                        ws.send_pong(payload)
                    elif opcode == 0x1:
                        try:
                            data = json.loads(payload.decode("utf-8"))
                            hub.dispatch_input(data)
                        except Exception:
                            pass
            finally:
                hub.remove_ws_client(ws)
                ws.close()

        def do_POST(self):
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:
                payload = {}

            if parsed.path == "/api/input":
                self._send_json(hub.dispatch_input(payload))
                return
            if parsed.path == "/api/control-mode":
                m = str(payload.get("mode", "bg"))
                if m in ("bg", "full"):
                    hub.control_mode = m
                self._send_json({"ok": True, "control_mode": hub.control_mode})
                return
            if parsed.path == "/api/takeover/start":
                self._send_json(hub.start_takeover())
                return
            if parsed.path == "/api/takeover/return":
                note = str(payload.get("note", "")) if isinstance(payload, dict) else ""
                self._send_json(hub.return_to_agent(note))
                return
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/ws":
                self._handle_websocket()
                return

            if parsed.path == "/":
                body = HTML_PAGE.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/api/thumb":
                qs = parse_qs(parsed.query)
                mode = qs.get("mode", ["cua"])[0]
                wid = int(qs.get("wid", ["0"])[0])
                space = int(qs.get("space", ["0"])[0])
                page = qs.get("page", ["p1"])[0]
                force = "r" in qs
                jpg = hub.get_thumbnail(mode=mode, wid=wid, space=space, page=page, force_refresh=force)
                if not jpg:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(jpg)))
                self.end_headers()
                self.wfile.write(jpg)
                return

            if parsed.path == "/api/status":
                self._send_json(
                    {
                        "version": VIEWER_VERSION,
                        "mode": hub.mode,
                        "app_name": hub.app_name,
                        "pid": hub.pid,
                        "window_id": hub.window_id,
                        "ego_space": hub.ego_space,
                        "ego_page": hub.ego_page,
                        "url": hub.current_meta.get("url", ""),
                        "title": hub.current_meta.get("title", ""),
                        "fps": hub.actual_fps,
                        "frame_seq": hub.frame_seq,
                        "takeover_active": hub.takeover_active,
                        "recorded_count": len(hub.recorded_events),
                        "handoff_seq": hub.handoff_seq,
                        "waiting_agents": hub.waiting_agents,
                        "ws_clients": len(hub.clients),
                        "capture_paused": hub.capture_paused,
                        "error": hub.last_error,
                    }
                )
                return

            if parsed.path == "/api/windows":
                current_id = (
                    f"ego:{hub.ego_space}:{hub.ego_page}"
                    if hub.mode == "ego"
                    else f"cua:{hub.pid}:{hub.window_id}"
                )
                self._send_json({"current_id": current_id, "windows": hub.list_all_windows()})
                return

            if parsed.path == "/api/handoff":
                self._send_json({"handoff": hub.last_handoff, "seq": hub.handoff_seq})
                return

            if parsed.path == "/api/handoff/wait":
                qs = parse_qs(parsed.query)
                after_seq = int(qs.get("after", [str(hub.handoff_seq)])[0])
                timeout = min(1800.0, float(qs.get("timeout", ["600"])[0]))
                h = hub.wait_for_handoff(after_seq, timeout)
                if h is None:
                    self._send_json({"ok": False, "timeout": True}, 408)
                else:
                    self._send_json({"ok": True, "handoff": h})
                return

            if parsed.path == "/api/target":
                qs = parse_qs(parsed.query)
                try:
                    mode = qs.get("mode", ["cua"])[0]
                    app = qs.get("app", [hub.app_name])[0]
                    if mode == "ego":
                        space = int(qs["space"][0])
                        page = qs.get("page", ["p1"])[0]
                        hub.set_ego_target(space, page, app)
                        self._send_json({"ok": True, "mode": "ego", "space": space, "page": page, "app_name": app})
                    else:
                        pid = int(qs["pid"][0])
                        wid = int(qs["window_id"][0])
                        hub.set_cua_target(pid, wid, app)
                        self._send_json({"ok": True, "mode": "cua", "pid": pid, "window_id": wid, "app_name": app})
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 400)
                return

            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    return Handler


def http_get_json(url: str, timeout: float = 1.5) -> dict | None:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def cmd_serve(args: argparse.Namespace) -> int:
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(PID_FILE, "w") as f:
        f.write(str(os.getpid()))

    hub = LiveHub(
        mode=args.mode,
        pid=args.pid,
        window_id=args.window_id,
        ego_space=args.space,
        ego_page=args.page,
        app_name=args.app,
        fps=int(args.fps),
        quality=args.quality,
    )
    ThreadingHTTPServer.allow_reuse_address = True
    ThreadingHTTPServer.daemon_threads = True
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(hub))

    def handle_term(_signum, _frame):
        hub.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, handle_term)
    signal.signal(signal.SIGINT, handle_term)

    print(f"http://127.0.0.1:{args.port}", flush=True)
    try:
        server.serve_forever()
    finally:
        hub.stop()
        server.server_close()
        try:
            if os.path.exists(PID_FILE):
                with open(PID_FILE) as f:
                    if f.read().strip() == str(os.getpid()):
                        os.remove(PID_FILE)
        except Exception:
            pass
    return 0


def start_or_switch(args: argparse.Namespace, mode: str) -> int:
    base = f"http://127.0.0.1:{args.port}"
    existing = http_get_json(f"{base}/api/status")
    if existing is not None:
        if existing.get("version") != VIEWER_VERSION:
            cmd_stop(args)
            for _ in range(30):
                time.sleep(0.1)
                if http_get_json(f"{base}/api/status", timeout=0.3) is None:
                    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                        if s.connect_ex(("127.0.0.1", args.port)) != 0:
                            break
        else:
            if mode == "ego":
                qs = urllib.parse.urlencode(
                    {"mode": "ego", "space": args.space, "page": args.page, "app": args.app}
                )
            else:
                qs = urllib.parse.urlencode(
                    {"mode": "cua", "pid": args.pid, "window_id": args.window_id, "app": args.app}
                )
            res = http_get_json(f"{base}/api/target?{qs}", timeout=2.0)
            if res and res.get("ok"):
                print(base)
                return 0

    os.makedirs(STATE_DIR, exist_ok=True)
    log_fh = open(LOG_FILE, "ab")
    cmd = [
        sys.executable,
        os.path.realpath(__file__),
        "serve",
        "--mode",
        mode,
        "--port",
        str(args.port),
        "--pid",
        str(getattr(args, "pid", 0)),
        "--window-id",
        str(getattr(args, "window_id", 0)),
        "--space",
        str(getattr(args, "space", 0)),
        "--page",
        str(getattr(args, "page", "p1")),
        "--app",
        args.app,
        "--fps",
        str(args.fps),
        "--quality",
        str(args.quality),
    ]
    subprocess.Popen(
        cmd,
        stdout=log_fh,
        stderr=log_fh,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    for _ in range(30):
        time.sleep(0.15)
        st = http_get_json(f"{base}/api/status", timeout=0.5)
        if st is not None:
            print(base)
            return 0
    print(f"Failed to start cua-live-viewer on {base}", file=sys.stderr)
    return 1


def cmd_status(args: argparse.Namespace) -> int:
    base = f"http://127.0.0.1:{args.port}"
    st = http_get_json(f"{base}/api/status")
    if st is None:
        print(json.dumps({"running": False, "viewer_url": base}))
        return 1
    st["running"] = True
    st["viewer_url"] = base
    print(json.dumps(st))
    return 0


def cmd_handoff(args: argparse.Namespace) -> int:
    base = f"http://127.0.0.1:{args.port}"
    res = http_get_json(f"{base}/api/handoff")
    if res and res.get("handoff"):
        print(res["handoff"]["prompt"] if args.prompt_only else json.dumps(res["handoff"], indent=2))
        return 0
    if os.path.exists(HANDOFF_FILE):
        with open(HANDOFF_FILE) as f:
            h = json.load(f)
        print(h["prompt"] if args.prompt_only else json.dumps(h, indent=2))
        return 0
    print("No handoff recorded yet.", file=sys.stderr)
    return 1


def cmd_wait_handoff(args: argparse.Namespace) -> int:
    base = f"http://127.0.0.1:{args.port}"
    st = http_get_json(f"{base}/api/status")
    if st is None:
        print("cua-live-viewer is not running", file=sys.stderr)
        return 1
    seq = st.get("handoff_seq", 0)
    url = f"{base}/api/handoff/wait?after={seq}&timeout={args.timeout}"
    try:
        with urllib.request.urlopen(url, timeout=args.timeout + 5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if data.get("ok") and data.get("handoff"):
            h = data["handoff"]
            print(h["prompt"] if args.prompt_only else json.dumps(h, indent=2))
            return 0
    except Exception as exc:
        print(f"wait-handoff ended: {exc}", file=sys.stderr)
    return 1


def cmd_stop(_args: argparse.Namespace) -> int:
    if not os.path.exists(PID_FILE):
        print("not running")
        return 0
    try:
        with open(PID_FILE) as f:
            pid = int(f.read().strip())
        os.kill(pid, signal.SIGTERM)
        print(f"stopped pid {pid}")
    except ProcessLookupError:
        try:
            os.remove(PID_FILE)
        except Exception:
            pass
        print("not running (cleaned stale pidfile)")
    return 0


def add_common_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--app", type=str, default="Background App")
    p.add_argument("--fps", type=int, default=120)
    p.add_argument("--quality", type=int, default=65)
    p.add_argument("--max-dim", type=int, default=2560)
    p.add_argument("--binary", type=str, default=shutil.which("cua-driver") or os.path.expanduser("~/.local/bin/cua-driver"))


def main() -> int:
    parser = argparse.ArgumentParser(prog="cua-live-viewer")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_watch = sub.add_parser("watch", help="Watch a native macOS window at 120Hz via ScreenCaptureKit + H.264")
    p_watch.add_argument("--pid", type=int, required=True)
    p_watch.add_argument("--window-id", type=int, required=True)
    add_common_args(p_watch)

    p_ego = sub.add_parser("watch-ego", help="Watch an off-screen ego-browser page via zero-disk WebSocket")
    p_ego.add_argument("--space", type=int, required=True)
    p_ego.add_argument("--page", type=str, default="p1")
    add_common_args(p_ego)

    p_serve = sub.add_parser("serve", help="Run viewer server in foreground")
    p_serve.add_argument("--mode", choices=["cua", "ego"], default="cua")
    p_serve.add_argument("--pid", type=int, default=0)
    p_serve.add_argument("--window-id", type=int, default=0)
    p_serve.add_argument("--space", type=int, default=0)
    p_serve.add_argument("--page", type=str, default="p1")
    add_common_args(p_serve)

    p_status = sub.add_parser("status", help="Show live viewer status")
    p_status.add_argument("--port", type=int, default=DEFAULT_PORT)

    p_ho = sub.add_parser("handoff", help="Print latest Return-to-Agent handoff summary")
    p_ho.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_ho.add_argument("--prompt-only", action="store_true")

    p_wh = sub.add_parser("wait-handoff", help="Block until user clicks Return to Agent")
    p_wh.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_wh.add_argument("--timeout", type=int, default=600)
    p_wh.add_argument("--prompt-only", action="store_true")

    sub.add_parser("stop", help="Stop background live viewer")

    args = parser.parse_args()
    if args.cmd == "watch":
        return start_or_switch(args, "cua")
    if args.cmd == "watch-ego":
        return start_or_switch(args, "ego")
    if args.cmd == "serve":
        return cmd_serve(args)
    if args.cmd == "status":
        return cmd_status(args)
    if args.cmd == "handoff":
        return cmd_handoff(args)
    if args.cmd == "wait-handoff":
        return cmd_wait_handoff(args)
    if args.cmd == "stop":
        return cmd_stop(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
