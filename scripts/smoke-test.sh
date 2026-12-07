#!/usr/bin/env bash
set -euo pipefail

# Automated smoke test for cua-driver-live-panel (macOS)

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TMP_BIN="$(mktemp -t cua-stream-engine-test)"
trap 'rm -f "$TMP_BIN"' EXIT

echo "1/4 Checking Python syntax..."
python3 -m py_compile "$ROOT_DIR/engine/server.py"
echo "    OK"

echo "2/4 Checking shell script syntax..."
bash -n "$ROOT_DIR/install.sh"
bash -n "$ROOT_DIR/scripts/setup-mcp.sh"
bash -n "$ROOT_DIR/scripts/smoke-test.sh"
echo "    OK"

echo "3/4 Compiling StreamEngine.swift (strict zero-error check)..."
swiftc -O "$ROOT_DIR/engine/StreamEngine.swift" \
  -framework AppKit \
  -framework ApplicationServices \
  -framework CoreGraphics \
  -framework CoreMedia \
  -framework CoreVideo \
  -framework ScreenCaptureKit \
  -framework VideoToolbox \
  -o "$TMP_BIN"
echo "    OK ($(ls -lh "$TMP_BIN" | awk '{print $5}'))"

echo "4/4 Testing StreamEngine binary protocol handshake & window catalog..."
python3 - "$TMP_BIN" <<'PY'
import json, struct, subprocess, sys

bin_path = sys.argv[1]
proc = subprocess.Popen([bin_path], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

def read_pkt():
    hdr = proc.stdout.read(5)
    assert len(hdr) == 5, f"short header: {hdr!r}"
    ptype = hdr[0]
    length = struct.unpack(">I", hdr[1:])[0]
    body = b""
    while len(body) < length:
        chunk = proc.stdout.read(length - len(body))
        assert chunk, "EOF mid-packet"
        body += chunk
    return ptype, body

t, b = read_pkt()
assert t == 5, f"expected event packet 5, got {t}"
ev = json.loads(b.decode())
assert ev.get("event") == "ready", f"unexpected init event: {ev}"

proc.stdin.write(b'{"cmd":"list_windows","req_id":1}\n')
proc.stdin.flush()
t2, b2 = read_pkt()
assert t2 == 5
ev2 = json.loads(b2.decode())
assert ev2.get("event") == "windows_list" and ev2.get("req_id") == 1
print(f"    OK (ready + listed {len(ev2.get('windows', []))} macOS windows)")

proc.stdin.write(b'{"cmd":"quit"}\n')
proc.stdin.flush()
proc.wait(timeout=3)
PY

echo "ALL SMOKE TESTS PASSED."
