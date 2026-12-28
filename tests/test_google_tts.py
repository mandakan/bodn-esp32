# tests/test_google_tts.py — tests for the host-side speech helper
import json
import math
import sys
import wave
from array import array
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import google_tts  # noqa: E402
import generate_story_tts  # noqa: E402
import generate_tts  # noqa: E402

VOICE = {"name": "A", "model": "m", "locale": "sv-SE", "prompt": "Läs."}


def tone(seconds):
    n = round(seconds * google_tts.SAMPLE_RATE)
    return array("h", (round(9000 * math.sin(i / 8)) for i in range(n)))


def clip(*parts):
    """Alternate silence and tone: clip(silence, tone, silence, ...)."""
    out = array("h")
    for i, seconds in enumerate(parts):
        out += tone(seconds) if i % 2 else google_tts.silence(seconds)
    return out


def test_cut_trims_silence():
    (piece,) = google_tts.cut(clip(1.0, 0.5, 2.0))
    expected = 0.5 + google_tts.LEAD + google_tts.TAIL
    assert len(piece) / google_tts.SAMPLE_RATE == pytest.approx(expected, abs=0.03)


def test_cut_of_silence_is_empty():
    assert google_tts.cut(google_tts.silence(1)) == []


def test_cut_ignores_the_silence_inside_a_word():
    # The second word has a 0.35 s stop in it, like "åtta".
    pieces = google_tts.cut(clip(0.2, 0.4, 0.8, 0.3, 0.35, 0.3, 0.7, 0.4, 0.2), 3)
    assert len(pieces) == 3
    assert len(pieces[1]) > len(pieces[0]) * 1.5


def test_cut_gives_up_when_silences_are_alike():
    assert google_tts.cut(clip(0.2, 0.4, 0.5, 0.4, 0.5, 0.4, 0.2), 2) == []


def test_level_makes_quiet_and_loud_clips_alike():
    loud = google_tts.level(tone(0.5))
    quiet = google_tts.level(array("h", (s // 6 for s in tone(0.5))))
    assert max(loud) == pytest.approx(max(quiet), rel=0.02)
    assert max(loud) <= 32768 * 10 ** (google_tts.PEAK / 20)


def test_level_does_not_let_one_peak_keep_a_clip_quiet():
    speech = array("h", (s // 6 for s in tone(0.5)))
    spiked = array("h", speech)
    spiked[6000] = 32000
    plain, limited = google_tts.level(speech), google_tts.level(spiked)
    assert max(limited[:5000]) == pytest.approx(max(plain[:5000]), rel=0.02)
    assert max(limited) <= 32768 * 10 ** (google_tts.PEAK / 20)


def test_synthesize_retries_empty_and_overlong_takes(monkeypatch):
    takes = [google_tts.silence(1), tone(9), tone(0.6)]
    monkeypatch.setattr(google_tts, "_request", lambda *a: takes.pop(0))
    assert google_tts.synthesize("Ja!", VOICE, "Läs.")
    assert takes == []


def test_synthesize_reports_a_text_it_cannot_say(monkeypatch):
    monkeypatch.setattr(google_tts, "_request", lambda *a: google_tts.silence(1))
    with pytest.raises(google_tts.TTSError):
        google_tts.synthesize("Ja!", VOICE, "Läs.")


def test_clip_hash_follows_text_voice_and_prompt():
    base = google_tts.clip_hash("Ja!", VOICE, "Läs.")
    assert base == google_tts.clip_hash("Ja!", dict(VOICE), "Läs.")
    assert base != google_tts.clip_hash("Nej!", VOICE, "Läs.")
    assert base != google_tts.clip_hash("Ja!", dict(VOICE, name="B"), "Läs.")
    assert base != google_tts.clip_hash("Ja!", VOICE, "Viska.")


def test_story_pause_becomes_silence(monkeypatch, tmp_path):
    monkeypatch.setattr(generate_story_tts, "REPO_ROOT", tmp_path)
    monkeypatch.setattr(google_tts, "synthesize", lambda *a: tone(0.5))
    path = tmp_path / "a.wav"
    assert generate_story_tts.generate_wav("Hej. {pause 1.5} Fri!", VOICE, "", path)
    seconds = (path.stat().st_size - 44) / 2 / google_tts.SAMPLE_RATE
    assert seconds == pytest.approx(2.5, abs=0.01)


def test_manifest_groups_name_known_keys_once():
    manifest = json.loads((ROOT / "assets" / "audio" / "tts.json").read_text())
    grouped = [key for group in manifest["groups"] for key in group]
    assert len(grouped) == len(set(grouped))
    assert set(grouped) <= set(manifest["keys"])
    batches = list(generate_tts.batches(manifest["keys"], manifest["groups"]))
    assert sorted(k for b in batches for k in b) == sorted(manifest["keys"])


def test_bilingual_keys_hold_one_word_in_each_language():
    manifest = json.loads((ROOT / "assets" / "audio" / "tts.json").read_text())
    grouped = [key for group in manifest["groups"] for key in group]
    sv, en = generate_tts.load_strings("sv"), generate_tts.load_strings("en")
    for key in manifest["bilingual"]:
        assert key in manifest["keys"] and key not in grouped
        assert sv[key].split(", ") == en[key].split(", ")[::-1]
        assert len(sv[key].split(", ")) == 2


def test_committed_clips_are_in_device_format():
    clips = [*generate_tts.CLIPS_DIR.rglob("*.wav")]
    clips += generate_story_tts.STORIES_DIR.glob("*/tts/*/*.wav")
    assert clips
    for path in clips:
        with wave.open(str(path), "rb") as wav:
            form = (wav.getframerate(), wav.getnchannels(), wav.getsampwidth())
        assert form == (16000, 1, 2), path


@pytest.mark.parametrize("tool", [generate_tts, generate_story_tts])
def test_committed_clips_say_the_current_text(tool, monkeypatch, capsys):
    """A text, voice or instruction changed: run the generator, commit the clips."""
    monkeypatch.setattr(sys, "argv", ["tool", "--dry-run"])
    tool.main()
    assert "would generate" not in capsys.readouterr().out
