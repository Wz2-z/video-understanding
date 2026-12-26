# Detailed Workflows & Escalation Recipes

Companion reference to [SKILL.md](../SKILL.md). For installation, sandbox details, file-size/FPS tables, and common errors, see [troubleshooting.md](./troubleshooting.md).

All helper commands below refer to `<SKILL_DIR>/scripts/video_prep.py` ([../scripts/video_prep.py](../scripts/video_prep.py)) and stage outputs inside `<SCRATCH_DIR>` (e.g., `<Artifact Directory Path>/scratch/video/`).

---

## Workflow A: Local or User-Dropped Media

1. **Inspect and prepare the file (sandboxed):**

   ```powershell
   python "<SKILL_DIR>/scripts/video_prep.py" prepare-local "<INPUT_FILE>" --out-dir "<SCRATCH_DIR>"
   ```

   *(If `<INPUT_FILE>` lives outside both the workspace and `<Artifact Directory Path>/scratch/` and the sandbox blocks access, retry with `BypassSandbox: true`; note that `read_file` runs outside the terminal sandbox and can read ready `<= 95 MB` local files directly.)*

   * **Already ready (`<= 95 MB`, supported container/codecs):** Script prints `READY` along with codec and audio-stream info. Call `read_file` directly on the original path. Do **not** pre-trim files `<= 95 MB`—`read_file` slices `StartTime`/`EndTime` natively and preserves exact timestamps.
   * **Oversized (`> 95 MB`) + specific timestamp range requested:** Use `trim` instead of splitting the whole file:

     ```powershell
     python "<SKILL_DIR>/scripts/video_prep.py" trim "<INPUT_FILE>" --start "05:10" --end "06:30" --out-dir "<SCRATCH_DIR>"
     ```
   * **Oversized (`> 95 MB`) + full file needed:** If MP4-compatible (H.264/HEVC + AAC/MP3 or silent), `prepare-local` instant stream-copy splits (`-c copy`) into `< 95 MB` parts (`PREPARED_SPLIT_COPY`) preserving original timestamp offsets. Pass `--reencode` only if you explicitly want to downscale instead of splitting.
   * **Unsupported container (`.mov`, `.mkv`, `.avi`) or incompatible codecs:** Script losslessly remuxes (`<= 95 MB`) or re-encodes/splits into `< 95 MB` H.264/AAC `.mp4` (or `.m4a`) parts in `<SCRATCH_DIR>`.
   * **Silent video note:** If `prepare-local` reports no audio stream, pass `ContentLayers: ["frames"]` only to `read_file`.

2. For slide decks, presentations, static coding/whiteboard recordings, or targeted timestamp checks, consider **Tier 1.5 (`extract-scenes` / `sample-frames`)** below; otherwise read the ready file(s) using the **Two-Pass `read_file` Strategy**.

---

## Tier 0.5 — YouTube Storyboard Visual Skim (`storyboard` + `ImageOptions`)

Use when `inspect-json` reports `Storyboards:` availability and you want a fast, low-bandwidth visual overview of a YouTube video before downloading any video stream.

1. **Fetch & stitch storyboard overview PNG (`BypassSandbox: true` — fetches `i.ytimg.com` JPEGs):**

   ```powershell
   python "<SKILL_DIR>/scripts/video_prep.py" storyboard "<SCRATCH_DIR>/<KEY>.info.json" --out-dir "<SCRATCH_DIR>" --max-sheets 8 --cols 2
   ```

   * Defaults: `--max-sheets 8`, `--cols 2`.
   * Selects up to `max-sheets` highest-resolution (`sb0`) storyboard sheets—aligned to chapter midpoints when `chapters` exist, or evenly spaced across the video—and stitches a single timestamp-labeled `<KEY>_storyboard.png` (temp JPEGs are removed automatically).
2. **Inspect the stitched sheet in one `read_file` call:**
   Call `read_file` on `<SCRATCH_DIR>/<KEY>_storyboard.png` with `ImageOptions: { MediaResolution: "high" }`.
3. **When to use Tier 0.5 vs Tier 1.5 / Tier 2B:**
   * **Tier 0.5** is ideal for verifying visual structure (talking head vs slides vs gameplay/UI), checking scene pacing, and pinpointing which exact timestamps deserve closer inspection—without downloading large video files.
   * **Escalate to Tier 1.5 or Tier 2B** whenever you need legible code, terminal output, equations, slide text, small UI details, or motion; storyboard thumbnails are low-resolution and cannot reliably read fine text.

---

## Tier 1 — Audio-Only (`read_file` + `AudioOptions`)

Compact audio is ~0.5–1 MB/min (100+ min fits under 95 MB). When Tier 0 has **no usable captions** (common on Bilibili) and the user asks for a general summary or Q&A, **start here** (matching `inspect-json`'s Tier 1-first `Recommendation:` and `Audio window guide:`).

1. **Stage audio:**
   * **Fresh download (`BypassSandbox: true`, `WaitMsBeforeAsync: 10000`, `NotificationTimeoutSeconds: 60`):** Run the exact **Tier 1** command printed by `inspect-json`. It uses `--load-info-json` when cached metadata is fresh (`< 4 h`), enforces `--match-filter "!is_live & !is_upcoming"`, prefers original-language audio (avoiding YouTube AI auto-dubbed tracks), and downloads compact `m4a` (`64K`).
   * **Already have `<KEY>.mp4` staged (sandboxed, instant lossless extract):** If an `.mp4` is already downloaded (e.g., after pivoting away from an unavailable `VideoOptions` call), extract the audio track locally without re-downloading:

     ```powershell
     ffmpeg -y -i "<SCRATCH_DIR>/<KEY>.mp4" -vn -c:a copy "<SCRATCH_DIR>/<KEY>.m4a"
     ```
2. **Read with `read_file` + `AudioOptions`:**
   * **Single-call rule (`<= 30 min`):** Whenever duration is `<= 30 min` (`1800000` ms), read the entire audio in **1 single `AudioOptions` call** (`StartTime: 0`, `EndTime: <duration_ms>`). Do **not** split `<= 30 min` audio across multiple calls.
   * For audio `> 30 min`, advance `StartTime`/`EndTime` in chunks up to `1800000` ms (30 min) per call as shown by `inspect-json`'s `Audio window guide:`.

---

## Tier 1.5 — Scene-Change Keyframes & Targeted Frame Sampling (`ImageOptions`)

Best for slide decks, conference talks, whiteboards, charts, architecture diagrams, burned-in text, discrete coding tutorials, or verifying specific moments without loading a full video into context. Always use `video_prep.py extract-scenes` or `sample-frames` rather than hand-rolling `PIL` or raw `ffmpeg drawtext` on Windows.

1. **Stage a legible video-only stream** (skip if `<KEY>.mp4` is already cached; `BypassSandbox: true`, `WaitMsBeforeAsync: 10000`, `NotificationTimeoutSeconds: 60`):
   * Run the **Tier 1.5** (video-only `720p`/`1080p`) command printed by `inspect-json`—omitting audio keeps file size smaller while preserving sharp IDE/slide text.
   * **Large-download guard (`> 150 MB`):** If `inspect-json` flags the full video-only download as `> 150 MB`, prefer the **sectioned Tier 1.5** (`--download-sections`) command it prints for only the needed chapter(s)/time range, or run **Tier 0.5 storyboard** first to choose target sections.
2. **Option A — Automatic scene-change keyframes (`extract-scenes`, sandboxed):**

   ```powershell
   python "<SKILL_DIR>/scripts/video_prep.py" extract-scenes "<SCRATCH_DIR>/<KEY>.mp4" --out-dir "<SCRATCH_DIR>/scenes" --sample-fps 2.0 --threshold 0.25 --max-frames 30 --contact-sheet
   ```

   * **Full CLI flags & defaults:** `[--start <TS>] [--end <TS>] [--threshold 0.25] [--max-frames 30] [--min-interval 1.0] [--width 1280] [--sample-fps 2.0] [--no-include-first] [--contact-sheet] [--cols 3]`.
   * **`--sample-fps`:** Defaults to `2.0` (10–30x faster on 30/60fps videos). Pass `--sample-fps 0` only when every single frame must be scanned (e.g., brief sub-second flashes).
   * **Chapter scoping:** Pass `--start "05:00" --end "10:00"` on long local/cached files to restrict extraction (filenames and labels still display original video timestamps).
   * **Threshold tuning:** Lower `--threshold` to `0.10`–`0.15` for subtle slide/whiteboard updates; raise to `0.35`–`0.45` (or raise `--min-interval`, e.g., `3.0`) for busy camera motion.
3. **Option B — Exact timestamps or uniform interval sampling (`sample-frames`, sandboxed):**
   Use when you already know exact timestamps of interest (e.g., from Tier 1 audio or chapters) or want evenly spaced snapshots across a segment without hand-rolling `ffmpeg`/`PIL`:

   ```powershell
   # Specific timestamps + Windows-safe labeled contact sheet
   python "<SKILL_DIR>/scripts/video_prep.py" sample-frames "<SCRATCH_DIR>/<KEY>.mp4" --out-dir "<SCRATCH_DIR>/samples" --timestamps "2,6,02:16,04:04" --contact-sheet

   # Uniform interval across a range
   python "<SKILL_DIR>/scripts/video_prep.py" sample-frames "<SCRATCH_DIR>/<KEY>.mp4" --out-dir "<SCRATCH_DIR>/samples" --interval 30 --start "01:00" --end "08:00" --contact-sheet
   ```

   * **Full CLI contract & defaults:** `sample-frames <input_file> --out-dir <dir> (--timestamps <T1,T2,...> | --interval <SEC> [--start <T>] [--end <T>]) [--max-frames 24] [--width 1280] [--contact-sheet] [--cols 3]`.
   * Validates timestamps against media duration (skipping out-of-range entries with a note), caps output at `--max-frames` (default `24`, uniformly subsampling while keeping first and last), and writes `<stem>_sample_NNN_<ts_slug>.png` plus `<stem>_sample_contact_sheet.png` when `--contact-sheet` is set.
4. **Read the contact sheet first:**
   Inspect `<stem>_contact_sheet.png` or `<stem>_sample_contact_sheet.png` in one `read_file` call (`ImageOptions: { MediaResolution: "high" }`), then call `read_file` on specific individual PNGs only where you need dense code, charts, equations, or small text. Stop as soon as the question is answered.

---

## Tier 2 — Native Video (`read_file` + `VideoOptions`)

Always prefer H.264 (`avc1`) + AAC (`mp4a`), original-language audio preference (avoiding AI auto-dubs), and `--match-filter "!is_live & !is_upcoming"`. Run networked `yt-dlp` calls with `BypassSandbox: true`, `WaitMsBeforeAsync: 10000`, and `NotificationTimeoutSeconds: 60`.

* **Option 2A — Full compact video (`< 95 MB`):**
  Run the exact **Option 2A** command printed by `inspect-json`. It automatically caps landscape videos at `<= 480p` (`<= 360p` for ~20–45 min), raises the height cap (up to `854p`) for portrait/Shorts so text stays legible, and uses `--load-info-json` when fresh.
* **Option 2B — Targeted high-res clip (long videos, URL `?t=` timestamps, dense code/UI):**
  Run the exact **Option 2B** command printed by `inspect-json`, or use this fallback for direct `?t=` jumps without Step 0A (convert raw seconds like `?t=90` or HMS like `?t=1m30s` to `HH:MM:SS`, cover `max(0, T-15s)` to `T+45s`, and always put the sanitized time range in the filename to prevent cache collisions):

  ```powershell
  yt-dlp --no-playlist --match-filter "!is_live & !is_upcoming" --download-sections "*05:10-08:30" --force-keyframes-at-cuts -f "bv*[height<=720][vcodec^=avc1]+ba[acodec^=mp4a]/b[height<=720][vcodec^=avc1]/bv*[height<=720][ext=mp4]+ba[ext=m4a]/bv*[height<=720]+ba/b[height<=720]/b" --merge-output-format mp4 -o "<SCRATCH_DIR>/%(extractor_key)s_%(id)s_clip_05m10s-08m30s.mp4" '<URL>'
  ```

  *(Run Step 0A first if livestream/upcoming status is uncertain.)*
* **Oversized fallback (`> 95 MB`):**
  Run `video_prep.py prepare-local` (sandboxed) to instant stream-copy split into `< 95 MB` `.mp4` segments.

---

## Two-Pass `read_file` Strategy for Video

Always verify the file is `<= 95 MB` (or trimmed/split) before calling `read_file`.

* **Single-call probe rule (never fan out parallel `VideoOptions` calls on an untested `.mp4`):** Always start with **1 single `VideoOptions` call**—one call already covers up to **600 frames** (= **50 min** at `0.2` FPS!). Issuing parallel `VideoOptions` calls on an untested `.mp4` multiplies payload bloat if the video layer fails.
* **Immediate pivot if `VideoOptions` returns unavailable / empty:** If a `VideoOptions` call returns an unavailable or empty video layer even once, **stop calling `VideoOptions` immediately**—do not retry or probe the `.mp4` with other ranges or FPS values. Extract `.m4a` locally (`ffmpeg -y -i "<SCRATCH_DIR>/<KEY>.mp4" -vn -c:a copy "<SCRATCH_DIR>/<KEY>.m4a"`) and pair `AudioOptions` with `extract-scenes --contact-sheet` or `sample-frames --contact-sheet`.
* **Clip timestamp offset rule:** Trimmed (`trim`) and sectioned (`--download-sections`) clips start at `00:00`. Subtract the clip's start offset when passing `StartTime`/`EndTime` to `read_file`, and **add the offset back** when citing timestamps to the user.
* **Silent video rule:** If `prepare-local` reports no audio stream (or you downloaded a Tier 1.5 video-only file), pass `ContentLayers: ["frames"]` only.

1. **Pass 1 — Skim (broad overview, low token cost):**
   * `ContentLayers`: Default to `["frames"]` whenever clean Tier 0 `.transcript.txt` is available. Use `["frames", "transcript"]` only when Tier 0 had no usable captions; reserve `"audio"` for tone, music, or non-speech sounds.
   * `FPS`: `0.2` (1 frame / 5 s; up to 50 min/call) for long videos, or `0.5`–`1` for short clips (`<= 3 min`). Keep Pass 1 lean (`<= 30`–`60` frames).
   * `MediaResolution`: `"low"`. Advance `StartTime`/`EndTime` across sequential windows only if a single call cannot cover the range.
2. **Pass 2 — Deep Dive (zoom into key moments):**
   * Narrow `StartTime`/`EndTime` (ms) to the exact moment of interest.
   * `FPS`: `1` (or `2`–`4` for fast UI transitions/animations).
   * `MediaResolution`: `"high"` (for code, terminal output, slides, formulas, or small UI).
   * `ContentLayers`: `["frames"]` for visuals only, or `["frames", "audio"]` when spoken tone, music, or non-speech sound matters.
3. **Context & Timeout Hygiene:**
   * Video frames remain in conversation history and increase multimodal prefill time. In long sessions, recommend `/compact` (or a fresh chat) before heavy video analysis, prefer Tier 0.5 / Tier 1.5 (`extract-scenes` or `sample-frames --contact-sheet`) for static slides/talks, and avoid `XHigh` reasoning effort on multimodal video turns if approaching stream idle timeouts. Once audio/transcript + a contact sheet answer the user's question, stop and respond.
4. **Pre-Response Cleanup (sandboxed):**
   * After your final `read_file` call and before writing your final response, delete temporary `.mp4`/`.webm`/`.m4a`/audio files, split chunks, raw `.vtt`/`.srt` files, `*_storyboard.png`, and extracted scene/sample `.png` frames & contact sheets (`*_scene_*.png`, `*_sample_*.png`, `*_contact_sheet.png`, `*_sample_contact_sheet.png`) from `<SCRATCH_DIR>`—keeping only `.info.json` and `.transcript.txt` for follow-up questions unless the user asks to keep the media.
