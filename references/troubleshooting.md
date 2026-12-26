# Setup & Troubleshooting Reference

## 1. Prerequisites (Windows)

`yt-dlp` requires an external JavaScript runtime (EJS) for reliable YouTube
signature solving and `ffmpeg` for merging/trimming/splitting/scene extraction:

```powershell
# 1. yt-dlp with default extras (includes yt-dlp-ejs challenge solver)
python -m pip install --upgrade "yt-dlp[default]"

# 2. Deno (2.3+, auto-detected by yt-dlp and sandboxed by default)
winget install -e --id DenoLand.Deno --accept-source-agreements --accept-package-agreements

# 3. FFmpeg (includes ffprobe)
winget install -e --id Gyan.FFmpeg --accept-source-agreements --accept-package-agreements
```

If using **Node.js 20+** instead of Deno, pass `--js-runtimes node` to `yt-dlp`.

### Keeping `yt-dlp` Up to Date
YouTube changes extractors frequently. If downloads suddenly fail with HTTP 403
or extractor errors, update `yt-dlp`:

```powershell
python -m pip install --upgrade "yt-dlp[default]"
```

### Newly Installed Tools Not Visible in Current Session PATH
When `winget` installs `deno` or `ffmpeg`, their paths are added to the Windows
user `PATH` under `%LOCALAPPDATA%\Microsoft\WinGet\Packages\...` (or
`WinGet\Links`). If the current Antigravity process started before installation:
- Run `python "<SKILL_DIR>/scripts/video_prep.py" check` (runs `--version`
  checks in parallel) or `check --fast` (binary presence and off-PATH flags only,
  without spawning `--version` subprocesses) — it locates off-PATH binaries
  automatically and prints the exact `--ffmpeg-location "<DIR>"` and
  `--js-runtimes "deno:<DENO_EXE>"` flags (and `inspect-json` automatically
  bakes those flags into its generated `yt-dlp` commands).
- Restart Antigravity at convenience to pick up the updated Windows user `PATH`.

---

## 2. Windows Sandbox Boundaries (Empirically Verified)

| Operation | Standard Sandbox (`BypassSandbox: false`) | Notes |
| :--- | :--- | :--- |
| `video_prep.py check` / `check --fast`, `inspect-json`, `clean-vtt` | **Works** | Pure offline Python; reads skill scripts and scratch files cleanly. (`check --fast` skips `--version` subprocesses.) |
| `video_prep.py prepare-local`, `trim`, `extract-scenes`, & `sample-frames` (workspace/scratch files) | **Works** | WinGet-installed `ffmpeg`/`ffprobe` and `C:\Windows\Fonts` work inside the sandbox. |
| `deno` execution (WinGet package) | **Works** | Executable inside the sandbox. |
| `video_prep.py storyboard` | **Blocked** -> needs `BypassSandbox: true` | Fetches YouTube storyboard JPEGs over HTTPS from `i.ytimg.com`, stitches `<KEY>_storyboard.png` via `ffmpeg`, and deletes temp JPEGs. |
| `yt-dlp` networked requests (metadata, subtitles, audio, video, clips) | **Blocked** -> needs `BypassSandbox: true` | Fails inside sandbox with `SSL: CERTIFICATE_VERIFY_FAILED` / network isolation. |
| `prepare-local`, `trim`, `extract-scenes`, & `sample-frames` on local files outside workspace & scratch | **May be blocked** -> retry with `BypassSandbox: true` if denied | `read_file` itself runs outside the terminal sandbox and reads ready `<= 100 MB` files directly. |

---

## 3. File Size & Window Math for `read_file`

| Format / Resolution | Typical Bitrate | Approximate Size / Min | Fits in 95 MB |
| :--- | :--- | :--- | :--- |
| Audio-only `.m4a` (`64k`) | ~64 kbps | ~0.5 MB/min | ~190 min |
| Video `360p` H.264 `.mp4` | ~400–700 kbps | ~3–5 MB/min | ~20–30 min |
| Video `480p` H.264 `.mp4` | ~800–1300 kbps | ~6–10 MB/min | ~10–16 min |
| Video `720p` H.264 `.mp4` | ~1.5–3 Mbps | ~12–22 MB/min | ~4–8 min |
| Video `1080p` H.264 `.mp4` | ~3–6 Mbps | ~22–45 MB/min | ~2–4 min |

| `read_file` `VideoOptions` `FPS` | Default Window (60 frames) | Max Window per Call (600 frames) | Best Use |
| :--- | :--- | :--- | :--- |
| `0.2` (1 frame / 5 s) | 5 min | **50 min** | Skimming lectures, talks, long walkthroughs |
| `0.5` (1 frame / 2 s) | 2 min | **20 min** | Medium-paced tutorials, slides |
| `1` (default) | 1 min | **10 min** | Coding demos, UI walkthroughs, active scenes |
| `2`–`4` | 15–30 s | **2.5–5 min** | Fast UI glitches, animations, quick visual edits |

---

## 4. Tier 1.5 (`extract-scenes` & `sample-frames`), Cleanup & Codec Tips

* **Do not hand-roll `PIL` or raw `ffmpeg drawtext` contact sheets on Windows:**
  Python in this environment does not ship Pillow (`ModuleNotFoundError: No module named 'PIL'`), and hand-written `ffmpeg drawtext` commands frequently fail on Windows `C:` colon escaping or crash inside Fontconfig (`0xC0000005`). Always use `video_prep.py sample-frames --contact-sheet` (for custom `--timestamps` or `--interval`, default `--max-frames 24`, `--width 1280`, `--cols 3`) or `video_prep.py extract-scenes --contact-sheet` (for automatic scene cuts)—both are pure stdlib + Windows-safe `ffmpeg`.

* **Tuning `extract-scenes --sample-fps` and `--threshold`:**
  - `--sample-fps` defaults to `2.0` (evaluating 2 frames/sec before scene
    detection), making extraction 10–30x faster on 30/60fps videos. Lower to
    `1.0` on long slow slide decks, or pass `--sample-fps 0` to inspect every
    frame (needed only for brief sub-second visual flashes).
  - Default `--threshold 0.25` works well for standard slide changes and cuts.
  - Use `--threshold 0.10`–`0.15` for minimal slide transitions, whiteboards, or
    incremental code edits where only part of the screen updates.
  - Use `--threshold 0.35`–`0.45` (or higher `--min-interval`, e.g., `3.0`) for
    videos with frequent camera motion or animations.
  - Pass `--contact-sheet` (default `--cols 3`) to inspect all extracted
    keyframes in one `read_file` call before reading individual full-res PNGs.
  - When `inspect-json` flags a full Tier 1.5 video-only download as `> 150 MB`,
    prefer its sectioned Tier 1.5 (`--download-sections`) command or run Tier 0.5
    `storyboard` first to narrow target chapters.
* **H.264 + AAC codec preference:**
  YouTube often serves AV1 (`av01`) or VP9 (`vp9`) inside `.mp4` containers.
  Preferring `vcodec^=avc1` + `acodec^=mp4a` ensures reliable decoding in
  `read_file` and fast lossless stream-copy splitting.
* **Instant local `.mp4` splitting (`prepare-local`):**
  For local `.mp4` files `> 95 MB` that already use MP4-compatible codecs
  (H.264/HEVC + AAC/MP3 or silent), `prepare-local` stream-copy splits
  (`-c copy`) into `< 95 MB` parts in seconds without re-encoding. Pass
  `--reencode` if you prefer downscaling to a single smaller `.mp4` instead.
* **Cleaning raw `.vtt`/`.srt`, storyboard, and sample PNGs:**
  Passing `--remove-source` to `clean-vtt` automatically deletes the raw
  `.vtt`/`.srt` file once `--out <KEY>.transcript.txt` is written. During
  pre-response cleanup, also delete any leftover `.vtt`/`.srt` files,
  `*_storyboard.png`, and `*_sample_*.png` / `*_sample_contact_sheet.png` files
  alongside temporary media and scene PNGs (keeping only `.info.json` and
  `.transcript.txt`).

---

## 5. URL Timestamps & Common Online Video Errors

* **URL timestamp formats (`?t=`, `&t=`, `#t=`, `&start=`):**
  - Raw seconds: `?t=90`, `&t=90s`, `#t=125`, `&start=90` -> `01:30` / `02:05`
  - HMS format: `?t=1m30s`, `&t=1h02m15s`, `#t=2m10s` -> `01:30` / `01:02:15`
  - Convert to `--download-sections "*MM:SS-MM:SS"` (e.g., `T-15s` to `T+45s`).
* **`--load-info-json` signed URL expiry (~4–6 h):**
  When `<KEY>.info.json` is fresh (`< 4 h` old and signed URLs are not near
  expiry), `inspect-json` emits `--load-info-json "<json_path>"` (omitting the
  live URL) so Step 0C and Tier 1/1.5/2 downloads skip redundant scraping. Once
  stale, `inspect-json` falls back to the live `<URL>`. If a reused
  `--load-info-json` command returns HTTP 403 or an expired-link error, re-run
  Step 0A (`yt-dlp --skip-download --no-playlist --write-info-json ...`) to
  refresh `<KEY>.info.json`.
* **YouTube AI auto-dubbed audio & multi-`-orig` tracks:**
  Some YouTube videos include AI `dubbed-auto` audio tracks and multiple
  `*-orig` auto-caption variants (e.g., `de-orig` alongside `en-orig`).
  `inspect-json` infers the native language from original audio tracks and
  `variant=unified` captions, excludes `dubbed-auto` from audio size estimates,
  and bakes original-language audio preference into Tier 1/2 `-f` format
  strings. Pass `--lang <CODE>` to `inspect-json` only if you intentionally
  want a non-native subtitle language.
* **Cross-site subtitle resilience (`--sub-format vtt/srt/best`):**
  `inspect-json` emits `--sub-format vtt/srt/best` so sites that serve `.srt`
  instead of `.vtt` (e.g., Vimeo, Bilibili, Loom) download reliably.
  `clean-vtt` parses both `.vtt` (including YouTube's single-space placeholder
  cues) and `.srt`, defaulting to chapter-headed paragraph grouping via sibling
  `<KEY>.info.json` (or `--info-json <json_path>`); pass `--raw-lines` to keep
  individual cue lines.
* **HTTP 429 on subtitle download:**
  Never use subtitle wildcards (`en.*`, `zh.*`) or combine `--write-subs` with
  `--write-auto-subs`. Always run the **two-step Tier 0 flow**: fetch
  `--write-info-json` first, run `video_prep.py inspect-json` to pick the single
  best track (preferring manual over auto-captions and matching the video's
  native language), then download strictly that one `--sub-langs` code via the
  `--load-info-json` command printed by `inspect-json`.
* **Active livestreams & upcoming premieres (`is_live=True` / `is_upcoming`):**
  `inspect-json` flags active livestreams and upcoming premieres, and
  `--match-filter "!is_live & !is_upcoming"` makes media download commands fail
  fast instead of hanging indefinitely. Archived livestream VODs
  (`live_status=was_live`) download normally.
* **HTTP 429 / "Sign in to confirm you're not a bot":**
  Do **not** attempt to bypass CAPTCHAs or bot challenges. Inform the user that
  the site rate-limited or gated the request. If the user explicitly wants to
  authenticate their own session locally, they can configure their own cookies
  file (note: Firefox `--cookies-from-browser firefox` is generally smoother on
  Windows than Chrome/Edge due to App-Bound Encryption).
* **Age-restricted / private / members-only videos:**
  Report the restriction clearly; do not attempt to bypass access controls.
* **`read_file` `VideoOptions` returns unavailable / empty video layer:**
  Stop calling `VideoOptions` immediately—do **not** retry or probe the `.mp4`
  with different `StartTime`/`FPS` windows (each call appends another heavy
  `.mp4` payload into conversation history and triggers 5-minute stream idle
  timeouts). Pivot straight to **Tier 1 audio** (if `<KEY>.mp4` is already
  staged, run `ffmpeg -y -i "<SCRATCH_DIR>/<KEY>.mp4" -vn -c:a copy "<SCRATCH_DIR>/<KEY>.m4a"`
  and read `<= 30 min` in 1 `AudioOptions` call) paired with **Tier 1.5**
  (`extract-scenes --contact-sheet` or `sample-frames --contact-sheet`).
* **Bilibili videos (missing captions & empty descriptions):**
  Public Bilibili downloads rarely provide subtitles without authenticated
  cookies and often leave `description` empty. Check the `Tags:` line printed by
  `inspect-json` for topic/entity context, and start directly with **Tier 1
  (Audio-Only)**—following `inspect-json`'s `Audio window guide:` (1 single
  `AudioOptions` call covers up to 30 min / `1800000` ms). Escalate to
  `extract-scenes` or `sample-frames --contact-sheet` only when visuals or
  charts are needed.
* **No subtitles found at Tier 0:**
  Some videos disable captions or host non-text content. For general speech
  summaries/Q&A, start with **Tier 1 (Audio-Only)** (1 `AudioOptions` call if
  `<= 30 min`), and add **Tier 0.5 (Storyboard)**, **Tier 1.5 (Scene Keyframes /
  `sample-frames`)**, or **Tier 2 (Video)** only when visuals matter.
* **`--download-sections` cuts slightly off-frame:**
  Include `--force-keyframes-at-cuts` (requires `ffmpeg`) for exact timestamps,
  or widen the range by +/- 5 seconds when skipping re-encoding.
* **`--download-sections` fails on Windows with `[tls] IO error: End of file`:**
  `yt-dlp` delegates `--download-sections` HTTP fetching to `ffmpeg`, which does
  not inherit Windows system proxy (WinINET) settings automatically.
  - **One-off fix:** Pass `--proxy "http://127.0.0.1:<HTTP_PORT>"` to `yt-dlp`
    (forwarded to `ffmpeg`), or—when the compact `<=480p`/`<=360p` video fits
    under 95 MB—use **Option 2A** (`yt-dlp`'s native downloader).
  - **Persistent fix (only if your local proxy stays running on a fixed port):**
    Add `--proxy http://127.0.0.1:<HTTP_PORT>` to `%APPDATA%\yt-dlp\config.txt`.
    Use an **HTTP** proxy port (not `socks5://`, which `ffmpeg` does not support
    natively); note that a static `config.txt` proxy will cause `yt-dlp` to fail
    whenever that proxy is turned off or changes ports.
* **Stream idle timeout or slow multimodal video turns:**
  Stacking many video frames onto a large conversation history (e.g., 100k+
  tokens) or running `XHigh` reasoning on multimodal video turns can push
  time-to-first-token past stream idle limits. Keep turns fast by:
  - Running `/compact` (or starting a fresh chat) before heavy video analysis;
  - Using Medium/High reasoning instead of `XHigh` on video turns;
  - Defaulting to `ContentLayers: ["frames"]` whenever Tier 0 `.transcript.txt`
    already exists (avoiding redundant ASR or raw `"audio"` payload);
  - Never issue parallel `VideoOptions` probes on an untested `.mp4` or retry a
    failing `VideoOptions` call (1 call covers 600 frames = 50 min at `0.2` FPS);
  - Using **Tier 0.5 (`storyboard`)** or **Tier 1.5 (`extract-scenes --contact-sheet`
    / `sample-frames --contact-sheet`)** for visual orientation and slide-heavy
    talks (1 PNG image instead of dozens of video frames).
