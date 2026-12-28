#!/usr/bin/env python3
"""
Audio asset conversion pipeline for Bodn ESP32.

Source (high-quality) files live in assets/audio/source/:
  soundboard/bank_N/   — numbered slot files for each bank (0.wav – 7.wav)
  soundboard/arcade/   — shared arcade button sounds (0.wav – 4.wav)
  sfx/                 — UI and game sound effects
  music/               — background music
  recordings/{sv,en}/  — hand-recorded overrides for i18n TTS keys
  space/               — spaceship mode sounds (button/arcade WAV overrides)
  highfive/            — High-Five Friends game SFX (pop, clap, cheer, aww)

Generated speech is not in source/. It is committed in device format, in
assets/audio/tts/{sv,en}/ and assets/stories/<id>/tts/{sv,en}/, and only copied.

Per-story recordings live at assets/stories/<id>/recordings/<lang>/<node>.wav
and shadow generated story TTS via bodn.assets.resolve_voice on the device.

Kit sources are referenced from assets/audio/kits.json (may point into soundboard/).

Output routing (all 16 kHz mono PCM):
  Flash (firmware/sounds/) — SFX, flash TTS, soundboard manifest
  SD    (build/sounds/)    — soundbanks, arcade, kits/, music, recordings/
  SD    (build/tts_converted/) — SD TTS keys
  SD    (build/stories/<id>/recordings/) — per-story recorded narration

Use tools/sd-sync.py to copy build/ outputs to the SD card.
The soundboard manifest (firmware/sounds/manifest.json) is generated from
assets/audio/soundboard.json — never edit the device manifest by hand.

Usage:
  uv run python tools/convert_audio.py                  # convert everything
  uv run python tools/convert_audio.py --dry-run        # show what would be done
  uv run python tools/convert_audio.py --force          # reconvert even if up-to-date
  uv run python tools/convert_audio.py --no-normalize   # skip loudness normalization
"""

import argparse
import filecmp
import json
import re
import shutil
import struct
import subprocess
import sys
import wave
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent
ASSETS_DIR = REPO_ROOT / "assets" / "audio"
SOURCE_DIR = ASSETS_DIR / "source"
SOUNDBOARD_JSON = ASSETS_DIR / "soundboard.json"
KITS_JSON = ASSETS_DIR / "kits.json"
TTS_JSON = ASSETS_DIR / "tts.json"
TTS_CLIPS = ASSETS_DIR / "tts"
FIRMWARE_SOUNDS = REPO_ROOT / "firmware" / "sounds"
DEVICE_MANIFEST = FIRMWARE_SOUNDS / "manifest.json"
BUILD_DIR = REPO_ROOT / "build"
BUILD_SOUNDS = BUILD_DIR / "sounds"

# Target device format
FFMPEG_CONVERT = [
    "-ar",
    "16000",
    "-ac",
    "1",
    "-sample_fmt",
    "s16",
    "-acodec",
    "pcm_s16le",
]

# Source formats accepted (anything ffmpeg can decode)
AUDIO_EXTS = {".wav", ".mp3", ".flac", ".ogg", ".m4a", ".aac", ".wma", ".opus", ".aiff"}

# EBU R128 loudness normalization: -16 LUFS integrated, -1.5 dBTP true peak
LOUDNORM_FILTER = ["loudnorm=I=-16:TP=-1.5:LRA=11"]

_converted = 0
_skipped = 0
_missing = 0
_errors = 0


def check_ffmpeg():
    if not shutil.which("ffmpeg"):
        sys.exit("ERROR: ffmpeg not found. Install it: brew install ffmpeg")


# Loop files are trimmed to zero crossings within this many samples of each
# edge so seam wraps don't click. 160 samples = 10 ms at 16 kHz — long enough
# to find a crossing in any musical signal, short enough to be inaudible.
_LOOP_TRIM_WINDOW_SAMPLES = 160


def _zero_cross_trim_loop(path: Path) -> tuple[int, int] | None:
    """In-place trim a 16 kHz mono 16-bit PCM WAV to its nearest zero crossings.

    Looks within _LOOP_TRIM_WINDOW_SAMPLES at each edge for a sample whose
    absolute value is small AND whose sign matches the opposite edge's sign,
    so the wrap-around step is minimal.

    Returns (start_idx, end_idx) on success, None if the file isn't a format
    we can trim (will be left untouched and the caller continues).
    """
    try:
        with wave.open(str(path), "rb") as wav:
            if wav.getnchannels() != 1 or wav.getsampwidth() != 2:
                return None
            n_frames = wav.getnframes()
            if n_frames < 2 * _LOOP_TRIM_WINDOW_SAMPLES:
                return None
            framerate = wav.getframerate()
            raw = wav.readframes(n_frames)
    except (wave.Error, OSError):
        return None

    samples = struct.unpack("<{}h".format(n_frames), raw)
    window = min(_LOOP_TRIM_WINDOW_SAMPLES, n_frames // 4)

    # Find sample with smallest |value| in each edge window.
    start = min(range(window), key=lambda i: abs(samples[i]))
    end_off = min(range(window), key=lambda i: abs(samples[n_frames - 1 - i]))
    end = n_frames - end_off

    # Already at zero — skip rewrite.
    if start == 0 and end == n_frames:
        return start, end

    trimmed = samples[start:end]
    raw_out = struct.pack("<{}h".format(len(trimmed)), *trimmed)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(framerate)
        wav.writeframes(raw_out)
    return start, end


def _convert_file(src: Path, dst: Path, dry_run: bool, force: bool, normalize: bool) -> str:
    """
    Convert src → dst.  Returns 'converted', 'skipped', 'missing', or 'error'.
    """
    global _converted, _skipped, _missing, _errors

    if not src.exists():
        print(f"  missing   {src.relative_to(REPO_ROOT)}")
        _missing += 1
        return "missing"

    if not force and dst.exists() and dst.stat().st_mtime >= src.stat().st_mtime:
        _skipped += 1
        return "skipped"

    rel_src = src.relative_to(REPO_ROOT)
    rel_dst = dst.relative_to(REPO_ROOT)
    if dry_run:
        print(f"  would convert  {rel_src}  →  {rel_dst}")
        _converted += 1
        return "converted"

    dst.parent.mkdir(parents=True, exist_ok=True)
    # Skip loudnorm for loop files — normalization can add silence at edges
    use_norm = normalize and not src.stem.endswith("_loop")
    af_args = ["-af", *LOUDNORM_FILTER] if use_norm else []
    cmd = (
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src)]
        + af_args
        + FFMPEG_CONVERT
        + [str(dst)]
    )
    result = subprocess.run(cmd, capture_output=True)
    if result.returncode != 0:
        err = result.stderr.decode(errors="replace").strip()[-300:]
        print(f"  ERROR  {src.name}: {err}", file=sys.stderr)
        _errors += 1
        return "error"

    # Loop files: trim to zero crossings so the wrap-around doesn't click.
    if dst.suffix == ".wav" and dst.stem.endswith("_loop"):
        _zero_cross_trim_loop(dst)

    kib = dst.stat().st_size // 1024
    print(f"  converted  {rel_src}  →  {rel_dst}  ({kib} KiB)")
    _converted += 1
    return "converted"


def process_soundboard(dry_run: bool, force: bool, normalize: bool):
    """Convert soundboard source files and regenerate firmware/sounds/manifest.json."""
    if not SOUNDBOARD_JSON.exists():
        print("assets/audio/soundboard.json not found — skipping soundboard.")
        return

    with open(SOUNDBOARD_JSON) as f:
        raw = f.read()
    # Strip trailing commas before closing braces/brackets — JSON doesn't allow
    # them, but they're easy to leave when pasting stubs.
    raw = re.sub(r",(\s*[}\]])", r"\1", raw)
    try:
        sb = json.loads(raw)
    except json.JSONDecodeError as e:
        sys.exit(f"ERROR: soundboard.json is not valid JSON: {e}")

    manifest_banks = {}

    # --- Banks ---
    for bank_key, bank_val in sb.get("banks", {}).items():
        try:
            bank_idx = int(bank_key)
        except (ValueError, TypeError):
            continue

        # Build the device manifest entry: keep display fields, drop 'source'.
        manifest_bank = {}
        for field in ("name", "name_sv", "name_en", "color"):
            if bank_val.get(field):
                manifest_bank[field] = bank_val[field]

        manifest_slots = {}
        for slot_key, slot_val in bank_val.get("slots", {}).items():
            try:
                slot_idx = int(slot_key)
            except (ValueError, TypeError):
                continue

            # Convert source WAV if specified
            src_rel = slot_val.get("source") if isinstance(slot_val, dict) else None
            if src_rel:
                src = SOURCE_DIR / src_rel
                dst = BUILD_SOUNDS / f"bank_{bank_idx}" / f"{slot_idx}.wav"
                _convert_file(src, dst, dry_run, force, normalize)

            # Collect non-empty display labels for the manifest
            if isinstance(slot_val, dict):
                label = {k: v for k, v in slot_val.items() if k != "source" and v}
                if label:
                    manifest_slots[slot_key] = label
            elif isinstance(slot_val, str) and slot_val:
                manifest_slots[slot_key] = slot_val

        if manifest_slots:
            manifest_bank["slots"] = manifest_slots
        manifest_banks[bank_key] = manifest_bank

    # --- Arcade ---
    # Slot keys are button colors mapped to hardware indices (config.py PWM_CH_ARC*).
    arcade_color_to_idx = {"yellow": 0, "red": 1, "blue": 2, "green": 3, "white": 4}
    manifest_arcade = {}
    for slot_key, slot_val in sb.get("arcade", {}).get("slots", {}).items():
        slot_idx = arcade_color_to_idx.get(slot_key)
        if slot_idx is None:
            try:
                slot_idx = int(slot_key)
            except (ValueError, TypeError):
                continue

        src_rel = slot_val.get("source") if isinstance(slot_val, dict) else None
        if src_rel:
            src = SOURCE_DIR / src_rel
            dst = BUILD_SOUNDS / "arcade" / f"{slot_idx}.wav"
            _convert_file(src, dst, dry_run, force, normalize)

        # Collect display labels for the manifest
        if isinstance(slot_val, dict):
            label = {k: v for k, v in slot_val.items() if k not in ("source",) and v}
            if label:
                manifest_arcade[str(slot_idx)] = label

    # --- Write device manifest ---
    manifest = {"banks": manifest_banks}
    if manifest_arcade:
        manifest["arcade"] = manifest_arcade
    if dry_run:
        print(f"  would write  firmware/sounds/manifest.json")
    else:
        DEVICE_MANIFEST.parent.mkdir(parents=True, exist_ok=True)
        with open(DEVICE_MANIFEST, "w") as f:
            json.dump(manifest, f, indent=2, ensure_ascii=False)
            f.write("\n")
        print(f"  wrote  firmware/sounds/manifest.json")


def process_directory(
    category: str,
    dry_run: bool,
    force: bool,
    normalize: bool,
    target: str = "flash",
):
    """Convert all audio files in assets/audio/source/<category>/.

    Accepts any format ffmpeg can decode (wav, mp3, flac, ogg, m4a, etc.).
    Output is always .wav (16 kHz mono PCM).

    target: "flash" → firmware/sounds/<category>/
            "sd"    → build/sounds/<category>/
    """
    src_dir = SOURCE_DIR / category
    if not src_dir.exists():
        print(f"  assets/audio/source/{category}/ not found — skipping.")
        return

    sources = sorted(
        f for f in src_dir.rglob("*") if f.is_file() and f.suffix.lower() in AUDIO_EXTS
    )
    if not sources:
        print(f"  no audio files in assets/audio/source/{category}/")
        return

    dst_dir = (BUILD_SOUNDS if target == "sd" else FIRMWARE_SOUNDS) / category
    for src in sources:
        rel = src.relative_to(src_dir)
        dst = dst_dir / rel.with_suffix(".wav")
        _convert_file(src, dst, dry_run, force, normalize)


def _copy_clip(src: Path, dst: Path, dry_run: bool):
    """Copy generated speech, which is in device format and levelled already."""
    global _converted, _skipped
    if dst.exists() and filecmp.cmp(src, dst, shallow=False):
        _skipped += 1
        return
    rel_src, rel_dst = src.relative_to(REPO_ROOT), dst.relative_to(REPO_ROOT)
    if dry_run:
        print(f"  would copy  {rel_src}  →  {rel_dst}")
    else:
        dst.parent.mkdir(parents=True, exist_ok=True)
        # A new mtime, so that sd-sync.py replaces an older clip on the card
        shutil.copyfile(src, dst)
        print(f"  copied  {rel_src}  →  {rel_dst}")
    _converted += 1


def process_tts(dry_run: bool):
    """Copy i18n speech to flash or to the SD staging folder, as tts.json says."""
    keys = json.loads(TTS_JSON.read_text())["keys"]
    for src in sorted(TTS_CLIPS.rglob("*.wav")):
        if src.stem not in keys:
            print(f"  skip  {src.relative_to(REPO_ROOT)} (not in tts.json)")
            continue
        flash = keys[src.stem].get("storage", "sd") == "flash"
        dst_dir = FIRMWARE_SOUNDS / "tts" if flash else BUILD_DIR / "tts_converted"
        _copy_clip(src, dst_dir / src.relative_to(TTS_CLIPS), dry_run)


def process_story_tts(dry_run: bool, force: bool):
    """Assemble story scripts and speech into self-contained packages.

    assets/stories/{id}/tts/{lang}/*.wav → build/stories/{id}/tts/{lang}/*.wav
    assets/stories/{id}/script.py        → build/stories/{id}/script.py
    """
    stories = REPO_ROOT / "assets" / "stories"
    for src in sorted(stories.glob("*/tts/*/*.wav")):
        _copy_clip(src, BUILD_DIR / "stories" / src.relative_to(stories), dry_run)

    # Stage story scripts into build/stories/
    _stage_story_scripts(dry_run, force)


def process_story_recordings(dry_run: bool, force: bool, normalize: bool):
    """Convert per-story hand recordings to device format.

    Reads assets/stories/<id>/recordings/<lang>/<node>.wav (any ffmpeg-readable
    format) and writes build/stories/<id>/recordings/<lang>/<node>.wav at the
    device target format (16 kHz mono PCM).  These files shadow the generated
    story TTS via bodn.assets.resolve_voice — drop a recording for any node
    to override its TTS on the device.
    """
    stories_src = REPO_ROOT / "assets" / "stories"
    stories_dst = BUILD_DIR / "stories"
    if not stories_src.exists():
        return

    total = 0
    for story_dir in sorted(stories_src.iterdir()):
        rec_root = story_dir / "recordings"
        if not rec_root.is_dir():
            continue
        sources = sorted(
            f for f in rec_root.rglob("*") if f.is_file() and f.suffix.lower() in AUDIO_EXTS
        )
        if not sources:
            continue
        for src in sources:
            # rec_root/<lang>/<node>.ext  →  build/stories/<id>/recordings/<lang>/<node>.wav
            rel = src.relative_to(rec_root)
            dst = stories_dst / story_dir.name / "recordings" / rel.with_suffix(".wav")
            _convert_file(src, dst, dry_run, force, normalize)
            total += 1

    if total == 0:
        print("  no story recordings in assets/stories/*/recordings/")


def _stage_story_scripts(dry_run: bool, force: bool):
    """Copy story script.py files into build/stories/ for SD sync."""
    stories_dir = BUILD_DIR / "stories"
    assets_stories = REPO_ROOT / "assets" / "stories"

    if not assets_stories.exists():
        return

    for entry in sorted(assets_stories.iterdir()):
        src = entry / "script.py"
        if not src.is_file():
            continue
        dst = stories_dir / entry.name / "script.py"
        if not force and dst.exists() and dst.stat().st_mtime >= src.stat().st_mtime:
            continue
        if dry_run:
            print(f"  would copy  {src.relative_to(REPO_ROOT)}  →  {dst.relative_to(REPO_ROOT)}")
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            print(f"  copied  {src.relative_to(REPO_ROOT)}  →  {dst.relative_to(REPO_ROOT)}")


def process_kits(dry_run: bool, force: bool, normalize: bool):
    """Convert drum kit source files to SD card format.

    Reads assets/audio/kits.json and converts each drum sample to
    build/sounds/kits/{kit_name}/{drum_name}.wav (16 kHz mono PCM).
    sd-sync.py picks these up automatically via its recursive build/sounds/ sync.
    """
    if not KITS_JSON.exists():
        print("  assets/audio/kits.json not found — skipping kits.")
        return

    raw = KITS_JSON.read_text()
    raw = re.sub(r",(\s*[}\]])", r"\1", raw)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        sys.exit(f"ERROR: kits.json is not valid JSON: {e}")

    for kit_name, kit_cfg in data.get("kits", {}).items():
        name_en = kit_cfg.get("name_en", kit_name)
        print(f"  Kit: {name_en} ({kit_name})")
        for drum_name, drum_val in kit_cfg.get("drums", {}).items():
            src_rel = drum_val.get("source") if isinstance(drum_val, dict) else None
            if not src_rel:
                print(f"    {drum_name}: no source — skipped")
                continue
            src = SOURCE_DIR / src_rel
            dst = BUILD_SOUNDS / "kits" / kit_name / f"{drum_name}.wav"
            status = _convert_file(src, dst, dry_run, force, normalize)
            label = drum_val.get("en", drum_name) if isinstance(drum_val, dict) else drum_name
            print(f"    {label}: {status}")


def print_summary(dry_run: bool):
    label = "Would convert" if dry_run else "Converted"
    print(
        f"\n{label}: {_converted}  |  Up-to-date: {_skipped}  |  Missing source: {_missing}  |  Errors: {_errors}"
    )
    if _errors:
        sys.exit(1)


def main():
    parser = argparse.ArgumentParser(description="Convert audio assets for Bodn ESP32")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be converted without doing it",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Reconvert even if output is already up-to-date",
    )
    parser.add_argument(
        "--no-normalize",
        action="store_true",
        help="Skip EBU R128 loudness normalization (loudnorm)",
    )
    args = parser.parse_args()
    normalize = not args.no_normalize

    check_ffmpeg()

    print("=== Soundboard (→ SD) ===")
    process_soundboard(args.dry_run, args.force, normalize)

    print("\n=== SFX (→ flash) ===")
    process_directory("sfx", args.dry_run, args.force, normalize)

    print("\n=== Music (→ SD) ===")
    process_directory("music", args.dry_run, args.force, normalize, target="sd")

    print("\n=== Space (→ SD) ===")
    process_directory("space", args.dry_run, args.force, normalize, target="sd")

    print("\n=== High-Five Friends (→ SD) ===")
    process_directory("highfive", args.dry_run, args.force, normalize, target="sd")

    print("\n=== TTS (→ flash and SD) ===")
    process_tts(args.dry_run)

    print("\n=== Recordings (→ SD, i18n overrides) ===")
    process_directory("recordings", args.dry_run, args.force, normalize, target="sd")

    print("\n=== Drum kits (→ SD) ===")
    process_kits(args.dry_run, args.force, normalize)

    print("\n=== Story packages (TTS + scripts → SD) ===")
    process_story_tts(args.dry_run, args.force)

    print("\n=== Story recordings (→ SD, per-story overrides) ===")
    process_story_recordings(args.dry_run, args.force, normalize)

    print_summary(args.dry_run)


if __name__ == "__main__":
    main()
