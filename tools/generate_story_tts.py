#!/usr/bin/env python3
"""
TTS audio generator for Bodn Story Mode.

Discovers story scripts from assets/stories/*/script.py, extracts narration
text and choice labels per language, and generates WAV files with Google Cloud
Text-to-Speech. Setup: see tools/google_tts.py. Voice: assets/audio/tts.json.

Output, finished 16 kHz mono PCM next to each story's script:
  Scene narration → assets/stories/{story_id}/tts/{lang}/{node_id}.wav
  Choice labels   → assets/stories/{story_id}/tts/{lang}/{node_id}_choices.wav

Commit the clips together with assets/stories/tts_hashes.json. No two takes are the
same, so a clip that was listened to and approved cannot be generated again.
convert_audio.py assembles self-contained story packages under build/stories/.

Incremental: the hashes file holds text and voice of every clip.

Usage:
  uv run python tools/generate_story_tts.py
  uv run python tools/generate_story_tts.py --dry-run
  uv run python tools/generate_story_tts.py --force
  uv run python tools/generate_story_tts.py --lang sv
  uv run python tools/generate_story_tts.py --story peter_rabbit
"""

import argparse
import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import google_tts

REPO_ROOT = Path(__file__).parent.parent
STORIES_DIR = REPO_ROOT / "assets" / "stories"
HASHES_JSON = STORIES_DIR / "tts_hashes.json"
TTS_JSON = REPO_ROOT / "assets" / "audio" / "tts.json"

# Silence inserted where the author places a {pause} marker (seconds).
DEFAULT_PAUSE_SILENCE = 0.8
# Regex matching {pause} or {pause 1.2} markers in story text.
PAUSE_RE = re.compile(r"\{pause(?:\s+([\d.]+))?\}")

# Arcade button names — must match config.ARCADE_COLORS order:
# green (idx 0), blue (1), white (2), yellow (3), red (4)
ARC_BUTTON_NAMES = {
    "sv": ["grön", "blå", "vit", "gul", "röd"],
    "en": ["green", "blue", "white", "yellow", "red"],
}


def discover_stories():
    """Find all stories in assets/stories/. Returns list of (id, story_dict)."""
    stories = []

    if STORIES_DIR.exists():
        for entry in sorted(STORIES_DIR.iterdir()):
            script = entry / "script.py"
            if script.exists():
                ns = {}
                exec(script.read_text(), ns)
                s = ns.get("STORY")
                if s:
                    stories.append((s["id"], s))

    return stories


def load_hashes():
    if HASHES_JSON.exists():
        return json.loads(HASHES_JSON.read_text())
    return {}


def save_hashes(hashes):
    HASHES_JSON.parent.mkdir(parents=True, exist_ok=True)
    HASHES_JSON.write_text(json.dumps(hashes, indent=2, ensure_ascii=False) + "\n")


def split_on_pauses(text):
    """Split text on {pause} markers.

    Returns a list of (segment_text, pause_seconds) tuples.
    The pause after the last segment is 0.
    """
    segments = []
    last_end = 0
    for m in PAUSE_RE.finditer(text):
        seg = text[last_end : m.start()].strip()
        pause = float(m.group(1)) if m.group(1) else DEFAULT_PAUSE_SILENCE
        if seg:
            segments.append((seg, pause))
        last_end = m.end()
    trailing = text[last_end:].strip()
    if trailing:
        segments.append((trailing, 0))
    if not segments:
        segments.append((text, 0))
    return segments


def generate_wav(text, voice, prompt, out_path):
    """Synthesize text to WAV, with silence at its {pause} markers."""
    clip = google_tts.silence(0)
    try:
        for segment, pause_after in split_on_pauses(text):
            clip += google_tts.synthesize(segment, voice, prompt)
            clip += google_tts.silence(pause_after)
    except google_tts.TTSError as exc:
        google_tts.report_error(out_path.relative_to(REPO_ROOT), exc)
        return False
    google_tts.write_wav(out_path, clip)
    kib = out_path.stat().st_size // 1024
    print(f"  generated  {out_path.relative_to(REPO_ROOT)}  ({kib} KiB)", flush=True)
    return True


def build_choices_text(node, lang):
    """Build a sentence that reads out the choice labels.

    Swedish: "{Label} genom att trycka på {color}." — imperative label first,
    no conjugation issues.
    English: "Press {color} to {label}." — works since infinitive = imperative.
    """
    choices = node.get("choices", [])
    if not choices:
        return None
    button_names = ARC_BUTTON_NAMES.get(lang, ARC_BUTTON_NAMES["en"])

    parts = []
    for i, ch in enumerate(choices):
        if i >= len(button_names):
            break
        label = ch.get("label", {})
        text = label.get(lang, label.get("en", ""))
        if not text:
            continue
        # Strip trailing punctuation for clean sentence construction
        clean = text.rstrip("!.")
        if lang == "sv":
            # Label first (imperative), then button instruction
            parts.append(f"{clean} genom att trycka på {button_names[i]}.")
        else:
            # Lowercase for "to {verb}" construction
            parts.append(f"Press {button_names[i]} to {clean[0].lower() + clean[1:]}.")
    return " ".join(parts) if parts else None


def story_clips(story, lang):
    """Yield (clip name, text) for everything a story says in one language."""
    for node_id, node in story.get("nodes", {}).items():
        texts = node.get("text", {})
        text = texts.get(lang, texts.get("en", ""))
        if not text:
            continue
        yield node_id, text
        if story.get("narrate_choices", True):
            choices_text = build_choices_text(node, lang)
            if choices_text:
                yield f"{node_id}_choices", choices_text


def main():
    parser = argparse.ArgumentParser(description="Generate TTS for Bodn Story Mode")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--lang", metavar="LANG", help="Only this language (sv or en)")
    parser.add_argument("--story", metavar="ID", help="Only this story ID")
    args = parser.parse_args()

    stories = discover_stories()
    if not stories:
        print("No stories found in", STORIES_DIR)
        return

    voices = json.loads(TTS_JSON.read_text())["voices"]
    hashes = load_hashes()
    langs = [args.lang] if args.lang else list(voices)

    generated = skipped = errors = 0

    for story_id, story in stories:
        if args.story and story_id != args.story:
            continue

        for lang in langs:
            if lang not in voices:
                print(f"  WARNING: unknown lang '{lang}' — skipping")
                continue
            voice = voices[lang]
            prompt = story.get("tts_prompt", {}).get(lang, voice["story_prompt"])
            print(f"\n=== Story: {story_id} {lang.upper()} ({voice['name']}) ===")

            todo = []
            for name, text in story_clips(story, lang):
                path = STORIES_DIR / story_id / "tts" / lang / f"{name}.wav"
                hash_key = f"{story_id}/{lang}/{name}"
                h = google_tts.clip_hash(text, voice, prompt)
                if not args.force and hashes.get(hash_key) == h and path.exists():
                    skipped += 1
                elif args.dry_run:
                    print(f"  would generate  {path.relative_to(REPO_ROOT)}")
                    generated += 1
                else:
                    todo.append((hash_key, h, text, path))

            if not todo:
                continue
            with ThreadPoolExecutor(google_tts.WORKERS) as pool:
                results = pool.map(
                    lambda job: generate_wav(job[2], voice, prompt, job[3]), todo
                )
                for (hash_key, h, _, _), ok in zip(todo, results):
                    if ok:
                        generated += 1
                        hashes[hash_key] = h
                        save_hashes(hashes)  # an interrupted run keeps its clips
                    else:
                        errors += 1

    label = "Would generate" if args.dry_run else "Generated"
    print(f"\n{label}: {generated}  |  Up-to-date: {skipped}  |  Errors: {errors}")
    if errors:
        sys.exit(1)


if __name__ == "__main__":
    main()
