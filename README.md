# video-understanding

An [Antigravity](https://antigravity.google) agent skill for watching, summarizing, transcribing, and inspecting online videos (YouTube, YouTube Shorts, Loom, Vimeo, Bilibili, Twitch VODs, and other `yt-dlp`-supported sites) as well as local video, screen recordings, and audio clips.

It pairs a tiered media-preparation workflow with Antigravity's native `read_file` multimodal options (`VideoOptions`, `AudioOptions`, and `ImageOptions`) to keep bandwidth, token usage, and file sizes lean while escalating cleanly to keyframes or native video whenever visual details matter.

## Tiered Workflow

| Tier | When to Use | Mechanism |
| :--- | :--- | :--- |
| **Tier 0** (Captions) | Pure speech/content tasks (summaries, Q&A, podcasts, talks) with clean subtitles | Two-step `yt-dlp --write-info-json` -> `video_prep.py inspect-json` -> single-track subtitle fetch -> `clean-vtt` |
| **Tier 0.5** (Storyboard) | Fast visual overview / timeline skim on YouTube videos before downloading video | `video_prep.py storyboard` -> stitched timestamp-labeled PNG + `ImageOptions` |
| **Tier 1** (Audio) | Default next step when Tier 0 has no subtitles (e.g., Bilibili) for general summaries/Q&A, or when tone/music/emotion matters | Compact `.m4a` (`64k`) + `AudioOptions` (up to 30 min in 1 call) |
| **Tier 1.5** (Keyframes) | Slide decks, lectures, whiteboards, diagrams, burned-in text, charts, or targeted timestamp checks | Video-only stream + `video_prep.py extract-scenes` or `sample-frames --contact-sheet` + `ImageOptions` |
| **Tier 2** (Native Video) | Motion, live UI demos, scrolling code, animations, `?t=` timestamps, or explicit requests | Compact full video (2A) or targeted clip (2B) + Two-Pass `VideoOptions` |

Local or user-dropped media uses `video_prep.py prepare-local` (or `trim` for targeted ranges on oversized files) to verify compatibility and keep files within `read_file`'s 100 MB limit via lossless remuxing or fast stream-copy splitting.

## Repository Structure

```text
.
├── SKILL.md                      # Main skill instructions and routing rules
├── references/
│   ├── workflows.md              # Local media, Tier 0.5–2 recipes, Two-Pass read_file strategy
│   └── troubleshooting.md        # Prerequisites, sandbox boundaries, size/FPS math, common errors
└── scripts/
    └── video_prep.py             # Pure Python 3.9+ stdlib helper CLI
```

## Prerequisites

- **Python 3.9+** (standard library only — `scripts/video_prep.py` has no third-party Python dependencies)
- **`yt-dlp[default]`** (includes `yt-dlp-ejs` challenge solver)
- **`ffmpeg` & `ffprobe`**
- **Deno 2.3+** (recommended JS runtime for `yt-dlp`, or Node.js 20+)

### Windows Quick Install

```powershell
python -m pip install --upgrade "yt-dlp[default]"
winget install -e --id DenoLand.Deno --accept-source-agreements --accept-package-agreements
winget install -e --id Gyan.FFmpeg --accept-source-agreements --accept-package-agreements
```

Verify your environment with:

```powershell
python scripts/video_prep.py check
```

## Installation

Place this repository in your Antigravity user skills directory as `video-understanding`:

- **Global (all workspaces):**
  - Windows: `%USERPROFILE%\.gemini\config\skills\video-understanding\`
  - macOS / Linux: `~/.gemini/config/skills/video-understanding/`

For example:

```bash
git clone https://github.com/Wz2-z/video-understanding.git ~/.gemini/config/skills/video-understanding
```

## Helper Script (`scripts/video_prep.py`)

All subcommands except `storyboard` run completely offline:

- `check [--fast]` — Verify `yt-dlp`, `ffmpeg`, `ffprobe`, and JS runtime availability (detects off-PATH WinGet binaries automatically).
- `inspect-json <info.json>` — Summarize metadata, tags, chapters, heatmap peaks, storyboards, audio window guide, single best subtitle track (avoiding HTTP 429 and AI auto-dubs), cached files, size estimates, and ready-to-run tiered `yt-dlp` commands.
- `clean-vtt <file.vtt|.srt>` — Deduplicate and clean subtitles into chapter-headed paragraphs (or `--raw-lines`).
- `storyboard <info.json>` — Fetch and stitch YouTube storyboard JPEG sheets into a timestamp-labeled overview PNG.
- `prepare-local <media>` — Inspect, remux, instant stream-copy split, or transcode local media into `<= 95 MB` parts.
- `trim <media> --start <TS> --end <TS>` — Stream-copy trim a targeted clip from a large local media file.
- `extract-scenes <video>` — Extract timestamped scene-change PNG keyframes and an optional `--contact-sheet`.
- `sample-frames <video>` — Extract PNG frames at explicit `--timestamps` or uniform `--interval` with an optional Windows-safe `--contact-sheet`.
