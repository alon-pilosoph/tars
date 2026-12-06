"""How well and how fast TARS hears: the same recordings through any speech to text TARS can use, timed the same way.

    uv run python tools/hearing_bench.py --clips voice_data/hearing --set stt.provider=local \\
        --set stt.local_model=parakeet-110m
    uv run python tools/hearing_bench.py --clips voice_data/hearing --set stt.provider=local \\
        --set stt.local_url=http://localhost:8103/v1 --set stt.local_model=mlx-community/parakeet-tdt-0.6b-v2

--clips is a folder of 16 kHz mono WAVs and a set.json listing them: [{"file": "1.wav", "text": "what was said"}].
Each recording is handed over whole, as TARS hands over a request once you've stopped, after one untimed request to
load the model. The time is from handing it over to having the words: what's added after the end of speech. Words
that differ are counted the usual way (substitutions, insertions and deletions, over the reference's words), after
lowercasing, dropping punctuation and writing numbers as words. A row is added to --out.
"""

import argparse
import json
import re
import statistics
import sys
import time
import wave
from pathlib import Path

from latency_bench import apply

from voice_assistant.config import load_config
from voice_assistant.wiring import env_keys, make_recording_transcriber, with_keys

REPO = Path(__file__).parents[1]
ONES = [
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
    "thirteen",
    "fourteen",
    "fifteen",
    "sixteen",
    "seventeen",
    "eighteen",
    "nineteen",
]
TENS = {2: "twenty", 3: "thirty", 4: "forty", 5: "fifty", 6: "sixty", 7: "seventy", 8: "eighty", 9: "ninety"}


def spelled(n: int) -> str:
    if n >= 100:
        return spelled(n // 100) + " hundred" + ("" if n % 100 == 0 else " " + spelled(n % 100))
    return ONES[n] if n < 20 else TENS[n // 10] + ("" if n % 10 == 0 else " " + ONES[n % 10])


def words(text: str) -> list[str]:
    text = text.lower().replace("’", "'")
    clock = r"(\d+):(\d+)"
    text = re.sub(clock, lambda m: spelled(int(m[1])) + ("" if m[2] == "00" else " " + spelled(int(m[2]))), text)
    text = re.sub(r"\d+", lambda m: spelled(int(m[0])) if len(m[0]) < 4 else m[0], text)
    return re.sub(r"[^a-z' ]", " ", text).split()


def differ(reference: str, heard: str) -> tuple[int, int]:
    """Edits between the two (as words), and the reference's length."""
    ref, hyp = words(reference), words(heard)
    row = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        before, row[0] = row[:], i
        for j, h in enumerate(hyp, 1):
            row[j] = min(before[j] + 1, row[j - 1] + 1, before[j - 1] + (r != h))
    return row[-1], len(ref)


def pcm(path: Path) -> bytes:
    with wave.open(str(path)) as w:
        if (w.getframerate(), w.getnchannels(), w.getsampwidth()) != (16000, 1, 2):
            sys.exit(f"{path}: not 16 kHz mono 16-bit")
        return w.readframes(w.getnframes())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--clips", type=Path, required=True)
    parser.add_argument("--config", type=Path, default=REPO / "config.toml")
    parser.add_argument("--set", action="append", default=[], metavar="SECTION.KEY=VALUE")
    parser.add_argument("--label", default="", help="what to call this setup in the row (default: its settings)")
    parser.add_argument("--host", default="", help="the machine it ran on, for the row")
    parser.add_argument("--out", type=Path, default=REPO / "docs" / "hearing.jsonl")
    args = parser.parse_args()

    cfg = load_config(args.config)
    for unused in ("tts.provider=piper", "llm.local_model=unused"):  # only the hearing is used: the rest need no key
        apply(cfg, unused)
    for assignment in args.set:
        apply(cfg, assignment)
    env = REPO / ".env"
    cfg, _ = with_keys(cfg, env_keys(env))
    transcriber = make_recording_transcriber(cfg, env, None, spoken=True)
    clips = json.loads((args.clips / "set.json").read_text())

    def hear(audio: bytes) -> str:
        session = transcriber.session()
        session.feed(audio)
        try:
            return session.transcript()
        finally:
            session.close()

    hear(pcm(args.clips / clips[0]["file"]))
    took, edits, length = [], 0, 0
    for clip in clips:
        audio = pcm(args.clips / clip["file"])
        start = time.perf_counter()
        heard = hear(audio)
        took.append(time.perf_counter() - start)
        e, n = differ(clip["text"], heard)
        edits, length = edits + e, length + n
    took.sort()
    row = {
        "setup": args.label or " ".join(args.set),
        "host": args.host,
        "clips": len(clips),
        "set": args.clips.name,
        "median_s": round(statistics.median(took), 3),
        "p90_s": round(took[int(0.9 * (len(took) - 1))], 3),
        "words_differ_pct": round(100 * edits / max(length, 1), 1),
        "date": time.strftime("%Y-%m-%d"),
    }
    print(json.dumps(row))
    with args.out.open("a") as out:
        out.write(json.dumps(row) + "\n")


if __name__ == "__main__":
    main()
