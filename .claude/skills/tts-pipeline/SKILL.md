---
name: tts-pipeline
description: Generate, convert, and sync TTS audio for i18n strings and story narration. Use when adding or changing i18n keys on the TTS allowlist, authoring/editing story scripts, adding hand-recorded overrides, or when the device is missing spoken prompts. Covers generate_tts.py, generate_story_tts.py, convert_audio.py, and sd-sync.py.
---

# TTS pipeline

Two host-side TTS pipelines feed the device, both through Google Cloud
Text-to-Speech (Gemini 2.5 Pro TTS, voice Sulafat; `tools/google_tts.py`). Audio
always goes through `bodn.assets.resolve_voice()` at runtime — SD first, flash
fallback, with hand-recordings shadowing TTS at each layer.

Setup once: `gcloud auth login`, a Google Cloud project with
`texttospeech.googleapis.com` and `aiplatform.googleapis.com` enabled, and
`export GOOGLE_CLOUD_PROJECT=<project id>`.

- Voice and reading instructions are in `assets/audio/tts.json` (`voices`). Keep
  the instructions to a sentence or two: the model reads long ones aloud.
- Words played after one another go in a `groups` list there, so they are said in
  one request and sound alike.
- Two takes are never the same. Do not use `--force` on clips someone has
  listened to and approved; regenerate one with `--key KEY --force` instead
  (a key in a group brings its whole group).
- Clips are committed in device format (`assets/audio/tts/`,
  `assets/stories/{id}/tts/`) with their `tts_hashes.json`. Only changed texts are
  generated, so building an SD card from a clone needs no Google account. After a
  text change, run the generator and commit the clips: `test_google_tts.py` fails
  until then.
- Listen to every new clip. The tools catch empty and overlong takes, not wrong
  pronunciation.

## i18n TTS (game instructions, system alerts)

Source: `STRINGS` dicts in `firmware/bodn/lang/{sv,en}.py`.
Allowlist + voice config: `assets/audio/tts.json`.

- **Flash keys** (safety-critical, must work without SD):
  `bat_critical`, `bat_low`, `overlay_goodnight`.
  Copied to `firmware/sounds/tts/`.
- **SD keys** (game-mode-specific): copied to `build/tts_converted/`.

```bash
uv run python tools/generate_tts.py                  # all keys, all languages
uv run python tools/generate_tts.py --dry-run        # preview
uv run python tools/generate_tts.py --lang sv        # Swedish only
uv run python tools/generate_tts.py --key simon_watch  # single key
```

Runtime lookup: `from bodn.tts import say; say("simon_watch")`.

## Story TTS (narration + choice labels)

Source: `assets/stories/*/script.py`.
Output: `assets/stories/{story_id}/tts/{lang}/` (committed) → packaged into
`build/stories/{story_id}/` (`script.py` + `tts/{lang}/*.wav`).

```bash
uv run python tools/generate_story_tts.py
uv run python tools/generate_story_tts.py --dry-run
uv run python tools/generate_story_tts.py --story peter_rabbit
```

Runtime lookup inside `bodn/ui/story.py`:
`/stories/{id}/tts/{lang}/{node}.wav`.

## Hand-recorded overrides

Any TTS line can be replaced with a human recording — no code change needed.

- i18n: `assets/audio/source/recordings/{lang}/{key}.wav`
- Story: `assets/stories/{id}/recordings/{lang}/{node}.wav`
  (use the `_choices` suffix for choice narration)

Filenames must match the TTS key/node **exactly**. `convert_audio.py`
normalises the recording to 16 kHz mono PCM with loudnorm into
`build/sounds/recordings/…` or `build/stories/{id}/recordings/…`.

**Footgun:** if the source text changes after recording, the old recording
silently shadows the regenerated TTS. Delete or re-record the affected file.

## Full pipeline: generate → convert → sync to SD

```bash
uv run python tools/generate_tts.py                  # 1. i18n TTS
uv run python tools/generate_story_tts.py            # 2. story TTS
uv run python tools/convert_audio.py                 # 3. device format (16 kHz mono PCM)
uv run python tools/sd-sync.py /Volumes/BODN_SD      # 4. copy to card
```

`tools/sd-sync.py` runs steps 1–3 internally; `--no-build` skips regeneration,
`--build-only` skips the copy.

## Invariants

- Add new i18n strings to **both** `sv.py` and `en.py` (the `test_i18n.py`
  parity test enforces this).
- Only allowlisted keys in `assets/audio/tts.json` get TTS generated. Add the
  key there if you want spoken output.
- Swedish is the default language; English is the secondary.
- Flash TTS is reserved for safety-critical prompts. Put game-mode prompts on SD.
