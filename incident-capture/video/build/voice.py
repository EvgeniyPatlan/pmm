#!/usr/bin/env python3
"""Synthesizes one WAV per caption in scenes.json with piper, into tts/wav/, and writes tts/voice.json.

Run with the TTS venv: tts/.venv/bin/python build/voice.py [--voice en_US-lessac-high] [--speed 1.0]
voice.json maps each caption text to its WAV file and length; make.py --voice reads it.
"""
import argparse
import hashlib
import json
import re
import warnings
import wave
from pathlib import Path

warnings.filterwarnings("ignore", category=DeprecationWarning)
from piper_tts import PiperVoice, SynthesisConfig  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
TTS = ROOT / "tts"

# Spoken forms for text the voice would read badly; applied in order.
SPOKEN = [
    (r"from 10:06:06 to 10:10:07", "from ten oh six to ten ten"),
    (r"sys\.innodb_lock_waits", "sys dot innodb lock waits"),
    (r"(\d) s\b", r"\1 seconds"),
    (r"\bp99\b", "P 99"),
]


def spoken(text: str) -> str:
    for pattern, repl in SPOKEN:
        text = re.sub(pattern, repl, text)
    return text


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--voice", default="en_US-lessac-high")
    ap.add_argument("--speed", type=float, default=1.0, help="speaking rate; 1.1 is 10%% faster")
    args = ap.parse_args()
    voice = PiperVoice.load(str(TTS / f"{args.voice}.onnx"))
    cfg = SynthesisConfig(length_scale=1 / args.speed)
    out_dir = TTS / "wav"
    out_dir.mkdir(parents=True, exist_ok=True)
    scenes = json.loads((ROOT / "scenes.json").read_text())["scenes"]
    index = {"voice": args.voice, "speed": args.speed, "captions": {}}
    for scene in scenes:
        for cap in scene["captions"]:
            say = spoken(cap)
            key = hashlib.sha1(f"{args.voice}|{args.speed}|{say}".encode()).hexdigest()[:16]
            path = out_dir / f"{key}.wav"
            if not path.exists():
                with wave.open(str(path), "wb") as wf:
                    voice.synthesize_wav(say, wf, syn_config=cfg)
            with wave.open(str(path), "rb") as wf:
                seconds = wf.getnframes() / wf.getframerate()
            index["captions"][cap] = {"wav": str(path.relative_to(ROOT)), "seconds": round(seconds, 3)}
    (TTS / "voice.json").write_text(json.dumps(index, indent=1, ensure_ascii=False))
    total = sum(c["seconds"] for c in index["captions"].values())
    print(f"{len(index['captions'])} captions, {total:.1f} s of speech, voice {args.voice} x{args.speed}")


if __name__ == "__main__":
    main()
