#!/usr/bin/env bash
# Sync firmware to the ESP32 device via mpremote.
# Usage: ./tools/sync.sh [--clean] [--minimal]
#        ./tools/sync.sh PATH [PATH ...]
#   --clean    Wipe device filesystem before syncing
#   --minimal  Flash only boot.py, main.py, st7735.py, sdcard.py, and bodn/
#              (skip firmware/sounds/). Useful when the device is hanging
#              badly — press RST on the devkit, then run this immediately.
#   PATH…      Copy only the given files and reset. Accepts repo-relative
#              (firmware/bodn/web.py) or firmware-relative (bodn/web.py)
#              paths. The device path mirrors the firmware-relative form.
#              Fast path for iterating on one or two files.
#
# Reliability notes
# -----------------
# mpremote normally soft-resets the board and waits <= 10 s for a raw REPL.
# Our boot (5 s safe window + WiFi + NTP + display init) takes longer, so that
# fails with `could not enter raw repl`. tools/usb_prepare.py resets the board
# and stops it at an idle prompt first; `resume` then tells mpremote not to
# reset it again.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PORT="$(cd "$ROOT" && uv run python tools/usb_prepare.py)"
MPREMOTE="uv run mpremote connect $PORT resume"

# Targeted single/multi-file sync. Everything that isn't a flag is a
# path; resolve each to a (local_path, device_path) pair and issue a
# single mpremote invocation (one raw-REPL entry keeps it fast).
if [ $# -gt 0 ] && [ "${1#--}" = "$1" ]; then
    cd "$ROOT/firmware"
    cmd=()
    for arg in "$@"; do
        # Strip leading firmware/ so the caller can paste repo-relative paths.
        rel="${arg#firmware/}"
        rel="${rel#./}"
        if [ ! -f "$rel" ]; then
            echo "sync.sh: not a file: $arg (looked for $ROOT/firmware/$rel)" >&2
            exit 2
        fi
        cmd+=( fs cp "$rel" ":$rel" + )
    done
    echo "Deploying ${#} file(s) via USB..."
    $MPREMOTE "${cmd[@]}" reset
    exit 0
fi

if [ "${1:-}" = "--minimal" ]; then
    echo "Deploying core files (boot.py, main.py, st7735.py, sdcard.py, bodn/)..."
    cd "$ROOT/firmware"
    $MPREMOTE \
        fs cp boot.py :boot.py + \
        fs cp main.py :main.py + \
        fs cp st7735.py :st7735.py + \
        fs cp sdcard.py :sdcard.py + \
        fs cp -r bodn :bodn + \
        reset
    echo "Done."
    exit 0
fi

if [ "${1:-}" = "--clean" ]; then
    echo "Wiping device filesystem..."
    $MPREMOTE exec "
import os
def rm_rf(path):
    try:
        for entry in os.listdir(path):
            full = path + '/' + entry if path != '/' else '/' + entry
            if os.stat(full)[0] & 0x4000:
                rm_rf(full)
            else:
                os.remove(full)
        if path != '/':
            os.rmdir(path)
    except OSError:
        pass
rm_rf('/')
print('Device wiped.')
"
fi

echo "Cleaning local build artifacts..."
find "$ROOT/firmware" -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
find "$ROOT/firmware" -name '.DS_Store' -delete 2>/dev/null || true
find "$ROOT/firmware" -name '*.mpy' -delete 2>/dev/null || true
find "$ROOT/firmware" -name '*.bak' -delete 2>/dev/null || true
# Stale .ota-hashes.json inside firmware/ would leak to the device
rm -f "$ROOT/firmware/.ota-hashes.json"

echo "Deploying firmware..."
# Everything in one mpremote invocation = one raw-REPL entry.
# `fs cp -r . :/` overwrites existing files, so we don't need to rm first.
# Final `machine.reset()` kills the connection → mpremote exits non-zero,
# which is expected.
cd "$ROOT/firmware"
$MPREMOTE \
    fs cp -r . :/ + \
    reset
cd "$ROOT"

# Update OTA hashes so ota-push.py won't re-upload everything.
echo "Updating OTA hashes..."
uv run python -c "
import hashlib, json
from pathlib import Path
fw = Path('$ROOT/firmware')
hashes = {}
for p in sorted(fw.rglob('*.py')):
    if '__pycache__' not in p.parts:
        hashes[str(p.relative_to(fw))] = hashlib.md5(p.read_bytes()).hexdigest()
Path('$ROOT/.ota-hashes.json').write_text(json.dumps(hashes, indent=2) + '\n')
print(f'  {len(hashes)} files hashed')
"

echo "Done."
