"""
Shared speech synthesis for the TTS generators: Google Cloud Text-to-Speech,
Gemini 2.5 Pro TTS, one voice for every language.

Runs on the host only. The device never talks to Google, it plays the WAVs.

Setup, once:
  1. Install the gcloud CLI and run `gcloud auth login`.
  2. Pick a Google Cloud project with billing and enable
     texttospeech.googleapis.com and aiplatform.googleapis.com on it.
  3. export GOOGLE_CLOUD_PROJECT=<project id>   (or `gcloud config set project`)

Voice, model, locale and reading instructions live in assets/audio/tts.json.
Keep the instructions to a sentence or two: the model reads long ones aloud.

The model now and then returns silence or adds words of its own. Every take is
therefore checked for length against its text and asked for again when it
cannot be right. That does not catch a mispronounced word: listen to new clips.
"""

import base64
import hashlib
import io
import json
import math
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import wave
from array import array

URL = "https://texttospeech.googleapis.com/v1/text:synthesize"
SAMPLE_RATE = 16000  # what the device plays
WORKERS = 6  # requests at once; the quota is per minute

FRAME = SAMPLE_RATE // 100  # 10 ms
QUIET = 0.02  # a frame below this share of the clip's peak level is silence
LEAD = 0.1  # kept before the first loud frame: a soft "f" starts here (seconds)
TAIL = 0.15  # kept after the last loud frame (seconds)
LIST_GAP = 0.3  # shortest silence between two entries of a list (seconds)
LIST_RATIO = 1.25  # and it is this much longer than any silence inside a word
ATTEMPTS = 6

SOURCE_GAIN = -8  # dB asked of Google: at 0 its speech is often clipped
LEVEL = -13  # dBFS of the vowels in a finished clip, see level()
PEAK = -1.5  # dBFS no sample goes above


class TTSError(Exception):
    pass


def _gcloud(*args):
    try:
        done = subprocess.run(["gcloud", *args], capture_output=True, text=True)
    except FileNotFoundError:
        raise TTSError("gcloud not found. See the setup in tools/google_tts.py.")
    if done.returncode != 0:
        raise TTSError(f"gcloud {' '.join(args)}: {done.stderr.strip()[-300:]}")
    return done.stdout.strip()


_login_lock = threading.Lock()
_login = {}


def _credentials():
    """Access token and project id, looked up once per run."""
    with _login_lock:
        if not _login:
            project = os.environ.get("GOOGLE_CLOUD_PROJECT") or _gcloud(
                "config", "get-value", "project"
            )
            if not project or project == "(unset)":
                raise TTSError("set GOOGLE_CLOUD_PROJECT to your Google Cloud project.")
            _login["project"] = project
            _login["token"] = _gcloud("auth", "print-access-token")
        return _login["token"], _login["project"]


def _request(text, voice, prompt):
    """One call to the API. Returns 16-bit mono samples at SAMPLE_RATE."""
    token, project = _credentials()
    body = {
        "input": {"prompt": prompt, "text": text},
        "voice": {
            "languageCode": voice["locale"],
            "name": voice["name"],
            "modelName": voice["model"],
        },
        "audioConfig": {
            "audioEncoding": "LINEAR16",
            "sampleRateHertz": SAMPLE_RATE,
            "volumeGainDb": SOURCE_GAIN,
        },
    }
    headers = {
        "Authorization": f"Bearer {token}",
        "x-goog-user-project": project,
        "Content-Type": "application/json",
    }
    for attempt in range(8):
        try:
            req = urllib.request.Request(URL, json.dumps(body).encode(), headers)
            with urllib.request.urlopen(req, timeout=120) as res:
                raw = base64.b64decode(json.load(res)["audioContent"])
            with wave.open(io.BytesIO(raw), "rb") as wav:
                return array("h", wav.readframes(wav.getnframes()))
        except urllib.error.HTTPError as exc:
            if exc.code not in (429, 500, 503) or attempt == 7:
                raise TTSError(f"{exc.code}: {exc.read().decode()[:300]}")
            if exc.code == 429:
                print("  waiting for the per-minute quota", flush=True)
            time.sleep(15 if exc.code == 429 else 3)
        except (urllib.error.URLError, TimeoutError) as exc:
            if attempt == 7:
                raise TTSError(str(exc))
            time.sleep(3)


def _voiced(samples):
    """One bool per 10 ms frame: is anything heard?"""
    levels = [
        max((abs(s) for s in samples[i : i + FRAME]), default=0)
        for i in range(0, len(samples), FRAME)
    ]
    floor = max(max(levels, default=0) * QUIET, 60)
    return [level > floor for level in levels]


def cut(samples, count=1):
    """Cut samples at their longest silences into `count` pieces, each trimmed.

    A fixed limit does not work: Swedish "åtta" and "nitton" hold a silence of
    their own of up to 0.4 s. Returns [] when nothing is heard, or when the
    silences between words do not stand out from those inside them.
    """
    frames = [i for i, sound in enumerate(_voiced(samples)) if sound]
    if not frames:
        return []
    gaps = sorted(
        ((b - a, a, b) for a, b in zip(frames, frames[1:]) if b - a > 1), reverse=True
    )
    if len(gaps) < count - 1:
        return []
    chosen = sorted(gaps[: count - 1], key=lambda gap: gap[1])
    if chosen:
        shortest = gaps[count - 2][0]
        inside = gaps[count - 1][0] if len(gaps) >= count else 0
        if shortest < LIST_GAP * 100 or shortest < inside * LIST_RATIO:
            return []

    starts = [frames[0]] + [b for _, _, b in chosen]
    ends = [a for _, a, _ in chosen] + [frames[-1]]
    lead, tail = round(LEAD * SAMPLE_RATE), round(TAIL * SAMPLE_RATE)
    return [
        samples[max(0, a * FRAME - lead) : (b + 1) * FRAME + tail]
        for a, b in zip(starts, ends)
    ]


def level(samples):
    """Bring a clip to the loudness every other clip has.

    ffmpeg's loudnorm cannot do this: it needs three seconds or more to measure,
    and left single words up to 8 dB apart. This measures the louder parts of the
    speech (the vowels), so a word full of "s" is not made too loud.
    """
    step = SAMPLE_RATE // 20
    power = [
        sum(s * s for s in samples[i : i + step]) / step
        for i in range(0, max(1, len(samples) - step), step)
    ]
    heard = sorted(p for p in power if p > max(power) / 100)
    if not heard:
        return samples
    vowels = math.sqrt(heard[int(len(heard) * 0.8)]) / 32768
    gain = 10 ** (LEVEL / 20) / vowels
    top = 32768 * 10 ** (PEAK / 20)
    knee = top * 0.6

    def limit(value):
        # Straight up to the knee, then bent so that it never passes the top:
        # one sharp peak must not keep the whole clip quiet.
        size = abs(value)
        if size > knee:
            size = knee + (top - knee) * math.tanh((size - knee) / (top - knee))
        return int(math.copysign(size, value))

    return array("h", (limit(s * gain) for s in samples))


def length_ok(text, seconds):
    """Can `seconds` of speech be this text, no more and no less?"""
    letters = sum(c.isalnum() for c in text)
    pauses = sum(c in ".,:!?" for c in text[:-1])
    return max(0.15, letters * 0.03) <= seconds <= 2 + letters * 0.16 + pauses * 1.2


def synthesize(text, voice, prompt):
    """Say a text. Returns trimmed samples."""
    for _ in range(ATTEMPTS):
        pieces = cut(_request(text, voice, prompt))
        if pieces and length_ok(text, len(pieces[0]) / SAMPLE_RATE):
            return level(pieces[0])
    raise TTSError(f"no usable take in {ATTEMPTS} attempts: {text!r}")


def synthesize_list(texts, voice, prompt):
    """Say several short texts in one breath and cut them apart.

    Words that are played after one another (numbers, "plus", "is") get the same
    pace and tone this way, which separate requests do not give.
    """
    joined = " ".join(t if t[-1] in ".!?" else t + "." for t in texts)
    for _ in range(ATTEMPTS):
        pieces = cut(_request(joined, voice, prompt), len(texts))
        if pieces and all(
            length_ok(t, len(p) / SAMPLE_RATE) for t, p in zip(texts, pieces)
        ):
            return [level(piece) for piece in pieces]
    raise TTSError(f"could not cut {len(texts)} texts apart: {joined!r}")


def silence(seconds):
    return array("h", bytes(2 * round(seconds * SAMPLE_RATE)))


def write_wav(path, samples):
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(samples.tobytes())


def clip_hash(text, voice, prompt):
    """Changes when the text, the voice or the instructions change."""
    parts = [text, voice["name"], voice["model"], voice["locale"], prompt]
    return hashlib.md5("\0".join(parts).encode()).hexdigest()[:12]


def report_error(what, exc):
    print(f"  ERROR  {what}: {exc}", file=sys.stderr)
