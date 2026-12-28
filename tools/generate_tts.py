#!/usr/bin/env python3
"""
TTS audio asset generator for Bodn ESP32.

Reads assets/audio/tts.json (key allowlist + voice config), pulls text from
firmware/bodn/lang/{sv,en}.py STRINGS dicts, and generates WAV files with Google
Cloud Text-to-Speech. Setup and voice: see tools/google_tts.py.

Flash keys → assets/audio/source/tts/{lang}/{key}.wav  (picked up by convert_audio.py)
SD keys    → build/tts/{lang}/{key}.wav                 (copy to SD card after converting)

Incremental: hashes of text and voice are cached in build/tts_hashes.json, next to
the clips they describe. Unchanged keys are skipped unless --force is given.

Keys listed together under "groups" in tts.json are said in one request and cut
apart, so that words played after one another sound alike. A group is always
generated whole.

Keys listed under "bilingual" hold one word in both languages ("katt, cat"). Each
word is said by the voice of its own language, and the two are joined.

Keys whose i18n text contains {} format placeholders are skipped automatically
(spoken audio cannot contain variable content).

Usage:
  uv run python tools/generate_tts.py
  uv run python tools/generate_tts.py --dry-run
  uv run python tools/generate_tts.py --force
  uv run python tools/generate_tts.py --lang sv
  uv run python tools/generate_tts.py --key simon_watch
"""

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import google_tts

REPO_ROOT = Path(__file__).parent.parent
FIRMWARE_DIR = REPO_ROOT / "firmware"
ASSETS_AUDIO = REPO_ROOT / "assets" / "audio"
TTS_JSON = ASSETS_AUDIO / "tts.json"
FLASH_SOURCE_DIR = ASSETS_AUDIO / "source" / "tts"
SD_STAGING_DIR = REPO_ROOT / "build" / "tts"
HASHES_JSON = REPO_ROOT / "build" / "tts_hashes.json"
BILINGUAL_PAUSE = 0.15  # added between the two words, on top of their own silence

# Add firmware/ to sys.path so we can import bodn.lang.{sv,en}
sys.path.insert(0, str(FIRMWARE_DIR))


def load_manifest():
    if not TTS_JSON.exists():
        sys.exit(f"ERROR: {TTS_JSON} not found.")
    with open(TTS_JSON) as f:
        return json.load(f)


def load_strings(lang):
    """Import STRINGS dict for the given language from firmware/bodn/lang/."""
    if lang == "sv":
        from bodn.lang.sv import STRINGS
    elif lang == "en":
        from bodn.lang.en import STRINGS
    else:
        sys.exit(f"ERROR: Unknown language '{lang}'")
    return STRINGS


def load_hashes():
    if HASHES_JSON.exists():
        with open(HASHES_JSON) as f:
            return json.load(f)
    return {}


def save_hashes(hashes):
    HASHES_JSON.parent.mkdir(parents=True, exist_ok=True)
    with open(HASHES_JSON, "w") as f:
        json.dump(hashes, f, indent=2, ensure_ascii=False)
        f.write("\n")


def batches(keys, groups):
    """Yield lists of keys to say together: the groups, then every other key alone."""
    grouped = set()
    for group in groups:
        grouped.update(group)
        yield list(group)
    for key in keys:
        if key not in grouped:
            yield [key]


def generate(batch, voice):
    """Synthesize a list of (key, text, path). Returns the keys that were written."""
    texts = [text for _, text, _ in batch]
    try:
        if len(batch) == 1:
            clips = [google_tts.synthesize(texts[0], voice, voice["prompt"])]
        else:
            clips = google_tts.synthesize_list(texts, voice, voice["prompt"])
    except google_tts.TTSError as exc:
        google_tts.report_error(", ".join(key for key, _, _ in batch), exc)
        return []
    for (_, _, path), clip in zip(batch, clips):
        google_tts.write_wav(path, clip)
        kib = path.stat().st_size // 1024
        print(f"  generated  {path.relative_to(REPO_ROOT)}  ({kib} KiB)", flush=True)
    return [key for key, _, _ in batch]


def output_path(key, meta, lang):
    flash = meta.get("storage", "sd") == "flash"
    return (FLASH_SOURCE_DIR if flash else SD_STAGING_DIR) / lang / f"{key}.wav"


def generate_bilingual(manifest, hashes, langs, only_key, force, dry_run):
    """Make the clips of the "bilingual" keys. Returns (generated, skipped, errors)."""
    keys = manifest.get("bilingual", [])
    voices = manifest["voices"]
    if not keys or (only_key and only_key not in keys):
        return 0, 0, 0

    jobs = []  # (key, lang, path, hash)
    words = {lang: [] for lang in voices}  # words of each language, in key order
    for lang in voices:
        other = next(name for name in voices if name != lang)
        strings = load_strings(lang)
        voice_id = json.dumps([voices[lang], voices[other]], sort_keys=True)
        for key in keys:
            words[lang].append(strings[key].split(", ")[0])
            if lang in langs:
                h = google_tts.clip_hash(strings[key], voices[lang], voice_id)
                path = output_path(key, manifest["keys"][key], lang)
                jobs.append((key, lang, path, h))

    if not force and all(
        hashes.get(f"{lang}/{key}") == h and path.exists()
        for key, lang, path, h in jobs
    ):
        return 0, len(jobs), 0

    print("\n=== TTS bilingual ===")
    if dry_run:
        for _, _, path, _ in jobs:
            print(f"  would generate  {path.relative_to(REPO_ROOT)}")
        return len(jobs), 0, 0

    try:
        clips = {
            lang: google_tts.synthesize_list(
                texts, voices[lang], voices[lang]["prompt"]
            )
            for lang, texts in words.items()
        }
    except google_tts.TTSError as exc:
        google_tts.report_error("bilingual keys", exc)
        return 0, 0, len(jobs)

    for key, lang, path, h in jobs:
        other = next(name for name in voices if name != lang)
        i = keys.index(key)
        pause = google_tts.silence(BILINGUAL_PAUSE)
        google_tts.write_wav(path, clips[lang][i] + pause + clips[other][i])
        print(f"  generated  {path.relative_to(REPO_ROOT)}")
        hashes[f"{lang}/{key}"] = h
    save_hashes(hashes)
    return len(jobs), 0, 0


def main():
    parser = argparse.ArgumentParser(description="Generate TTS audio for Bodn ESP32")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be done without generating",
    )
    parser.add_argument(
        "--force", action="store_true", help="Regenerate even if text is unchanged"
    )
    parser.add_argument(
        "--lang", metavar="LANG", help="Only generate for this language (sv or en)"
    )
    parser.add_argument("--key", metavar="KEY", help="Only generate for this i18n key")
    args = parser.parse_args()

    manifest = load_manifest()
    voices_cfg = manifest["voices"]
    keys = manifest["keys"]
    overrides = manifest.get("overrides", {})

    groups = manifest.get("groups", [])

    hashes = load_hashes()
    langs = [args.lang] if args.lang else list(voices_cfg.keys())

    generated, skipped, errors = generate_bilingual(
        manifest, hashes, langs, args.key, args.force, args.dry_run
    )
    alone = [key for key in keys if key not in manifest.get("bilingual", [])]

    for lang in langs:
        if lang not in voices_cfg:
            print(f"WARNING: lang '{lang}' not in manifest voices — skipping.")
            continue
        voice = voices_cfg[lang]
        strings = load_strings(lang)
        lang_overrides = overrides.get(lang, {})

        print(f"\n=== TTS {lang.upper()} ({voice['name']}, {voice['model']}) ===")

        todo = []
        for batch_keys in batches(alone, groups):
            if args.key and args.key not in batch_keys:
                continue

            batch = []
            fresh = True
            for key in batch_keys:
                # Per-language override takes priority over i18n strings
                text = lang_overrides.get(key, strings.get(key))
                if text is None:
                    print(f"  skip  {key}  (not in {lang} strings)")
                    continue
                # Keys with format placeholders cannot be spoken verbatim
                if "{" in text:
                    print(f"  skip  {key}  (contains placeholder: {text!r})")
                    continue

                path = output_path(key, keys[key], lang)
                batch.append((key, text, path))

                h = google_tts.clip_hash(text, voice, voice["prompt"])
                if hashes.get(f"{lang}/{key}") != h or not path.exists():
                    fresh = False

            if fresh and not args.force:
                skipped += len(batch)
            elif batch:
                todo.append(batch)

        if args.dry_run:
            for batch in todo:
                for _, _, path in batch:
                    print(f"  would generate  {path.relative_to(REPO_ROOT)}")
                    generated += 1
            continue

        with ThreadPoolExecutor(google_tts.WORKERS) as pool:
            for batch, done in zip(todo, pool.map(lambda b: generate(b, voice), todo)):
                generated += len(done)
                errors += len(batch) - len(done)
                for key, text, _ in batch:
                    if key in done:
                        h = google_tts.clip_hash(text, voice, voice["prompt"])
                        hashes[f"{lang}/{key}"] = h
                save_hashes(hashes)  # an interrupted run keeps its clips

    label = "Would generate" if args.dry_run else "Generated"
    print(f"\n{label}: {generated}  |  Up-to-date: {skipped}  |  Errors: {errors}")
    if errors:
        sys.exit(1)


if __name__ == "__main__":
    main()
