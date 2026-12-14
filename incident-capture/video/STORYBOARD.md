# Demo video: Incident Capture in PMM

Spec, approved 2026-12-14.

- Audience: the PMM team and DBAs. PMM and MySQL names are allowed. This is not the vendor-neutral talk cut.
- Length: up to 5 minutes, target about 4:45. Output is a 1920×1080, 30 fps H.264 MP4 with captions burned in, plus an SRT file.
- Narration: on-screen captions first. A synthetic voiceover comes in a later step, and the SRT is its script.
- Every number in a caption comes from the code, `docs/dba-guide/README.md`, `results/stage2/REPORT.md` or `results/NET-VS-RULES.md`.
- The captions follow the same style rules as the guide: no em or en dashes, no bold, no rhetorical questions.

## Scenes

The scene list, each scene's length and every caption are in `scenes.json`, which is the single source of truth. `build/make.py` turns it into the video.

| # | Scene | Source |
|---|---|---|
| 1 | Title | `scenes/title.html` |
| 2 | Problem: scrapes every 5 to 60 s, alerts late, evidence gone | `scenes/problem.html` |
| 3 | Idea: watch every second, burst, explain, suggest | `scenes/idea.html` |
| 4 | How it works | guide figure `00-architecture.png` |
| 5 | Inputs: 15 numbers a second | `scenes/inputs.html` |
| 6a | The shipped perceptron | guide figure `10-classifier-perceptron.png` |
| 6b | The lab DQN ensemble | guide figure `11-lab-network.png` |
| 6c | Why one neuron ships | `scenes/compare.html` |
| 7 | Live demo: lock storm in the lab, then three dashboards | `footage/*.webm`, `scenes/terminal.html` |
| 8 | Results | `scenes/results.html` |
| 9 | Close | `scenes/close.html` |

## Build

1. Cards: `build/render.sh` renders `scenes/*.html` to 1920×1080 PNGs (Playwright v1.49.1 container).
2. Footage: `build/record.js` records the Grafana dashboards for the demo incident (Playwright `recordVideo`, kiosk mode, scripted scroll).
3. Edit: `build/make.py` makes one clip per scene (a slow push-in on still images, trimmed footage), joins them, writes `out/captions.srt` and `out/captions.ass`, and burns the captions into `out/incident-capture-demo.mp4`.

## Step 2: voiceover (done 2026-12-14)

- TTS: piper 1.9.1 in `tts/.venv` with the `en_US-lessac-high` voice (`tts/*.onnx`; `en_US-ryan-high` also downloaded). Not checked in.
- `tts/.venv/bin/python build/voice.py [--voice NAME] [--speed X]` writes one WAV per caption to `tts/wav/` and `tts/voice.json`. Spoken-form fixes (times, "s" for seconds, sys.innodb_lock_waits) are in `SPOKEN` there.
- `python3 build/make.py --voice` times each caption to its speech plus 0.55 s and writes `out/incident-capture-demo-voice.mp4` (audio at -16 LUFS). `out/captions.srt` follows the last build.
