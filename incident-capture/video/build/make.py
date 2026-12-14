#!/usr/bin/env python3
"""Builds out/incident-capture-demo.mp4 from scenes.json: one clip per scene, joined, captions burned in.

Usage: build/make.py [--voice] [--only ID[,ID...]]
  --only   builds just those scenes into out/preview-<id>.mp4
  --voice  times each caption to its speech from tts/voice.json (run build/voice.py first) and adds the voice track
"""
import argparse
import json
import subprocess
import sys
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "out"
CLIPS = OUT / "clips"
W, H, FPS = 1920, 1080, 30
FADE = 0.35
LEAD = 0.15  # caption (and speech) starts this long into its slot
GAP = 0.55  # silence after each spoken caption
VOICE: dict | None = None  # caption text -> {"wav", "seconds"} when building with --voice


def caption_seconds(text: str, hold: float | None = None) -> float:
    if hold:
        return hold
    if VOICE is not None:
        if text not in VOICE:
            sys.exit(f"no speech for caption, run build/voice.py: {text[:60]}")
        return max(2.0, LEAD + VOICE[text]["seconds"] + GAP)
    return max(2.8, len(text) / 16 + 0.7)


def scene_seconds(scene: dict) -> float:
    return sum(caption_seconds(c) for c in scene["captions"]) + scene.get("pad", 0.0)


def run(cmd: list[str]) -> None:
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        sys.exit(f"ffmpeg failed for {cmd[-1]}:\n{res.stderr[-2000:]}")


def still_filter(scene: dict, frames: int) -> str:
    z0, z1 = scene.get("zoom", [1.0, 1.0])
    fx, fy = scene.get("focus", [0.5, 0.5])
    z = f"({z0}+({z1}-{z0})*on/{frames})"
    x = f"max(0,min(iw-iw/{z},iw*{fx}-iw/{z}/2))"
    y = f"max(0,min(ih-ih/{z},ih*{fy}-ih/{z}/2))"
    return (f"scale={W * 2}:{H * 2},zoompan=z='{z}':x='{x}':y='{y}':d={frames}:s={W}x{H}:fps={FPS},"
            f"fade=t=in:d={FADE},fade=t=out:st={frames / FPS - FADE:.3f}:d={FADE},format=yuv420p")


def make_clip(scene: dict) -> Path:
    dur = scene_seconds(scene)
    frames = round(dur * FPS)
    out = CLIPS / f"{scene['id']}.mp4"
    src = ROOT / scene["src"]
    if not src.exists():
        sys.exit(f"missing source for scene {scene['id']}: {src}")
    enc = ["-c:v", "libx264", "-preset", "medium", "-crf", "18", "-r", str(FPS), "-an", str(out)]
    if scene["kind"] == "still":
        run(["ffmpeg", "-y", "-v", "error", "-loop", "1", "-framerate", str(FPS), "-i", str(src),
             "-vf", still_filter(scene, frames), "-frames:v", str(frames), *enc])
    else:
        vf = (f"scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:white,"
              f"fps={FPS},tpad=stop_mode=clone:stop_duration={dur:.3f},"
              f"fade=t=in:d={FADE},fade=t=out:st={dur - FADE:.3f}:d={FADE},format=yuv420p")
        run(["ffmpeg", "-y", "-v", "error", "-ss", str(scene.get("start", 0)), "-i", str(src),
             "-vf", vf, "-t", f"{dur:.3f}", *enc])
    return out


def ts_srt(t: float) -> str:
    ms = round(t * 1000)
    return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"


def ts_ass(t: float) -> str:
    cs = round(t * 100)
    return f"{cs // 360000}:{cs // 6000 % 60:02}:{cs // 100 % 60:02}.{cs % 100:02}"


ASS_HEAD = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,Noto Sans,42,&H00FFFFFF,&H00FFFFFF,&H28202020,&H28202020,0,0,0,0,100,100,0,0,3,14,0,2,220,220,40,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def write_captions(scenes: list[dict]) -> tuple[Path, Path]:
    srt, ass, t, n = [], [ASS_HEAD], 0.0, 0
    for scene in scenes:
        for cap in scene["captions"]:
            d = caption_seconds(cap)
            n += 1
            start, end = t + LEAD, t + d - 0.15
            srt.append(f"{n}\n{ts_srt(start)} --> {ts_srt(end)}\n{cap}\n")
            ass.append(f"Dialogue: 0,{ts_ass(start)},{ts_ass(end)},Cap,,0,0,0,,{cap}\n")
            t += d
        t += scene.get("pad", 0.0)
    (OUT / "captions.srt").write_text("\n".join(srt))
    (OUT / "captions.ass").write_text("".join(ass))
    return OUT / "captions.srt", OUT / "captions.ass"


def write_voice_track(scenes: list[dict]) -> Path:
    """Lays each caption's speech at its caption start, with silence everywhere else."""
    first = VOICE[scenes[0]["captions"][0]]["wav"]
    with wave.open(str(ROOT / first), "rb") as wf:
        params = wf.getparams()
    rate, width = params.framerate, params.sampwidth * params.nchannels
    silence = lambda seconds: b"\0" * (round(seconds * rate) * width)  # noqa: E731
    pcm = bytearray()
    for scene in scenes:
        for cap in scene["captions"]:
            with wave.open(str(ROOT / VOICE[cap]["wav"]), "rb") as wf:
                if wf.getframerate() != rate or wf.getsampwidth() * wf.getnchannels() != width:
                    sys.exit(f"speech format differs for caption: {cap[:60]}")
                speech = wf.readframes(wf.getnframes())
            slot = round(caption_seconds(cap) * rate) * width
            chunk = silence(LEAD) + speech
            pcm += chunk[:slot] + b"\0" * max(0, slot - len(chunk))
        pcm += silence(scene.get("pad", 0.0))
    path = OUT / "voice.wav"
    with wave.open(str(path), "wb") as wf:
        wf.setparams(params)
        wf.writeframes(bytes(pcm))
    return path


def assemble(clips: list[Path], ass: Path, target: Path, voice: Path | None = None) -> None:
    lst = OUT / "clips.txt"
    lst.write_text("".join(f"file '{c}'\n" for c in clips))
    joined = OUT / "joined.mp4"
    run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(joined)])
    audio_in = ["-i", str(voice)] if voice else []
    audio_out = (["-map", "0:v", "-map", "1:a", "-af", "loudnorm=I=-16:TP=-1.5:LRA=11", "-ar", "48000",
                  "-c:a", "aac", "-b:a", "160k", "-shortest"] if voice else [])
    run(["ffmpeg", "-y", "-v", "error", "-i", str(joined), *audio_in, "-vf", f"ass={ass}", *audio_out,
         "-c:v", "libx264", "-preset", "slow", "-crf", "20", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
         str(target)])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="comma-separated scene ids to preview")
    ap.add_argument("--voice", action="store_true", help="time captions to speech and add the voice track")
    args = ap.parse_args()
    global VOICE
    if args.voice:
        VOICE = json.loads((ROOT / "tts" / "voice.json").read_text())["captions"]
    scenes = json.loads((ROOT / "scenes.json").read_text())["scenes"]
    if args.only:
        keep = set(args.only.split(","))
        scenes = [s for s in scenes if s["id"] in keep]
    CLIPS.mkdir(parents=True, exist_ok=True)
    clips = [make_clip(s) for s in scenes]
    _, ass = write_captions(scenes)
    name = "incident-capture-demo" + ("-voice" if args.voice else "")
    target = OUT / (f"preview-{args.only.replace(',', '-')}.mp4" if args.only else f"{name}.mp4")
    assemble(clips, ass, target, write_voice_track(scenes) if args.voice else None)
    total = sum(scene_seconds(s) for s in scenes)
    for s in scenes:
        print(f"{s['id']:<14} {scene_seconds(s):6.1f} s")
    print(f"total {total:.1f} s ({int(total // 60)}:{total % 60:04.1f}) -> {target}")


if __name__ == "__main__":
    main()
