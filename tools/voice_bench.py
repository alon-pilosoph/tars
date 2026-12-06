"""How fast TARS's voice is: the same sentences through any voice TARS can use, timed the same way.

    uv run python tools/voice_bench.py --set tts.provider=piper
    uv run python tools/voice_bench.py --set tts.provider=local --set tts.local_url=http://localhost:8103/v1 \\
        --set tts.model=mlx-community/Kokoro-82M-bf16 --set tts.voice=am_michael

Each of SENTENCES (typical replies, one to twenty words) is asked of the voice as TARS asks it, one sentence at a time,
after one untimed sentence to load or connect it. Two times for each: until its first audio arrives (what you wait
for; a voice that streams starts before it's finished) and until all of it has arrived. Both are measured for every
voice, streaming or not. A row is added to --out. A cloud voice is billed (a fraction of a cent a run).
"""

import argparse
import json
import statistics
import time
from pathlib import Path

from latency_bench import apply

from voice_assistant.config import load_config
from voice_assistant.wiring import env_keys, make_voice, with_keys

REPO = Path(__file__).parents[1]
SENTENCES = [
    "Sure.",
    "The news is on.",
    "Volume is at forty percent.",
    "Done, the air conditioner is off.",
    "Your timer is set for ten minutes.",
    "It's twenty two degrees in the living room.",
    "I turned the bedroom purifier on and set it to sleep mode.",
    "I'll remind you at six to take the laundry out of the machine.",
    "Why did the scarecrow win an award? Because he was outstanding in his field.",
    "Octopuses have three hearts, and two of them stop beating when they swim.",
    "Tomorrow looks clear, with a high of twenty six and a light wind in the afternoon.",
    "Canberra is the capital of Australia, not Sydney, which surprises a lot of people.",
]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--config", type=Path, default=REPO / "config.toml")
    parser.add_argument("--set", action="append", default=[], metavar="SECTION.KEY=VALUE")
    parser.add_argument("--label", default="", help="what to call this voice in the row (default: its settings)")
    parser.add_argument("--host", default="", help="the machine it ran on, for the row")
    parser.add_argument("--out", type=Path, default=REPO / "docs" / "voices.jsonl")
    args = parser.parse_args()

    cfg = load_config(args.config)
    for unused in ("stt.provider=local", "llm.local_model=unused"):  # only the voice is used: the rest need no key
        apply(cfg, unused)
    for assignment in args.set:
        apply(cfg, assignment)
    env = REPO / ".env"
    cfg, _ = with_keys(cfg, env_keys(env))
    voice = make_voice(cfg, env, root=REPO)
    width = voice.sample_rate * 2

    def say(text: str) -> tuple[float, float, float]:
        start, first, size = time.perf_counter(), None, 0
        for chunk in voice.stream(text):
            if first is None and chunk:
                first = time.perf_counter() - start
            size += len(chunk)
        return first or 0.0, time.perf_counter() - start, size / width

    voice.warm()
    say("One moment.")
    timed = [say(text) for text in SENTENCES]
    first, whole, audio = zip(*timed, strict=True)
    row = {
        "voice": args.label or " ".join(args.set),
        "host": args.host,
        "sentences": len(SENTENCES),
        "first_audio_median_s": round(statistics.median(first), 3),
        "first_audio_max_s": round(max(first), 3),
        "whole_median_s": round(statistics.median(whole), 3),
        "whole_max_s": round(max(whole), 3),
        "x_real_time": round(sum(audio) / sum(whole), 1),
        "date": time.strftime("%Y-%m-%d"),
    }
    print(json.dumps(row))
    with args.out.open("a") as out:
        out.write(json.dumps(row) + "\n")


if __name__ == "__main__":
    main()
