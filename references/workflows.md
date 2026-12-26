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

2. For slide decks, presentations, or static coding/whiteboard recordings, consider **Tier 1.5 (`extract-scenes`)** below; otherwise read the ready file(s) using the **Two-Pass `read_file` Strategy**.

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

Compact audio is ~0.5–1 MB/min (100+ min fits under 95 MB).

1. **Download audio (`BypassSandbox: true`, `WaitMsBeforeAsync: 10000`, `NotificationTimeoutSeconds: 60`):**
   Run the exact **Tier 1** command printed by `inspect-json`. It uses `--load-info-json` when cached metadata is fresh (`< 4 h`), enforces `--match-filter "!is_live & !is_upcoming"`, prefers original-language audio (avoiding YouTube AI auto-dubbed tracks), and downloads compact `m4a` (`64K`).
2. **Read with `read_file` + `AudioOptions`:**
   Pass `StartTime` and `EndTime` in milliseconds (default 5 min / `300000` ms, max 30 min / `1800000` ms per call).

---

## Tier 1.5 — Scene-Change Keyframes (`extract-scenes` + `ImageOptions`)

Best for slide decks, conference talks, whiteboards, architecture diagrams, burned-in text, and discrete coding tutorials. Uses far fewer tokens than native video while keeping crisp readable stills.

1. **Stage a legible video-only stream** (skip if `<KEY>.mp4` is already cached; `BypassSandbox: true`, `WaitMsBeforeAsync: 10000`, `NotificationTimeoutSeconds: 60`):
   * Run the **Tier 1.5** (video-only `720p`/`1080p`) command printed by `inspect-json`—omitting audio keeps file size smaller while preserving sharp IDE/slide text.
   * **Large-download guard (`> 150 MB`):** If `inspect-json` flags the full video-only download as `> 150 MB`, prefer the **sectioned Tier 1.5** (`--download-sections`) command it prints for only the needed chapter(s)/time range, or run **Tier 0.5 storyboard** first to choose target sections.
2. **Extract timestamped scene-change PNGs + labeled contact sheet (sandboxed):**

   ```powershell
   python "<SKILL_DIR>/scripts/video_prep.py" extract-scenes "<SCRATCH_DIR>/<KEY>.mp4" --out-dir "<SCRATCH_DIR>/scenes" --sample-fps 2.0 --threshold 0.25 --max-frames 30 --contact-sheet
   ```

   * **Full CLI flags & defaults:** `[--start <TS>] [--end <TS>] [--threshold 0.25] [--max-frames 30] [--min-interval 1.0] [--width 1280] [--sample-fps 2.0] [--no-include-first] [--contact-sheet] [--cols 3]`.
   * **`--sample-fps`:** Defaults to `2.0` (10–30x faster on 30/60fps videos). Pass `--sample-fps 0` only when every single frame must be scanned (e.g., brief sub-second flashes).
   * **Chapter scoping:** Pass `--start "05:00" --end "10:00"` on long local/cached files to restrict extraction (filenames and labels still display original video timestamps).
   * **Threshold tuning:** Lower `--threshold` to `0.10`–`0.15` for subtle slide/whiteboard updates; raise to `0.35`–`0.45` (or raise `--min-interval`, e.g., `3.0`) for busy camera motion.
3. **Read the contact sheet first:**
   Inspect `<SCRATCH_DIR>/scenes/<stem>_contact_sheet.png` in one `read_file` call (`ImageOptions: { MediaResolution: "high" }`), then call `read_file` on specific `<stem>_scene_NNN_MMmSSs.png` frames only where you need dense code, equations, or small text.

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

* **Clip timestamp offset rule:** Trimmed (`trim`) and sectioned (`--download-sections`) clips start at `00:00`. Subtract the clip's start offset when passing `StartTime`/`EndTime` to `read_file`, and **add the offset back** when citing timestamps to the user.
* **Silent video rule:** If `prepare-local` reports no audio stream (or you downloaded a Tier 1.5 video-only file), pass `ContentLayers: ["frames"]` only.

1. **Pass 1 — Skim (broad overview, low token cost):**
   * `ContentLayers`: Default to `["frames"]` whenever clean Tier 0 `.transcript.txt` is available. Use `["frames", "transcript"]` only when Tier 0 had no usable captions; reserve `"audio"` for tone, music, or non-speech sounds.
   * `FPS`: `0.2` (1 frame / 5 s; up to 50 min/call) for long videos, or `0.5`–`1` for short clips (`<= 3 min`). Keep Pass 1 lean (`<= 30`–`60` frames).
   * `MediaResolution`: `"low"`. Advance `StartTime`/`EndTime` across sequential windows if needed.
2. **Pass 2 — Deep Dive (zoom into key moments):**
   * Narrow `StartTime`/`EndTime` (ms) to the exact moment of interest.
   * `FPS`: `1` (or `2`–`4` for fast UI transitions/animations).
   * `MediaResolution`: `"high"` (for code, terminal output, slides, formulas, or small UI).
   * `ContentLayers`: `["frames"]` for visuals only, or `["frames", "audio"]` when spoken tone, music, or non-speech sound matters.
3. **Context & Timeout Hygiene:**
   * Video frames remain in conversation history and increase multimodal prefill time. In long sessions, recommend `/compact` (or a fresh chat) before heavy video analysis, prefer Tier 0.5 / Tier 1.5 `--contact-sheet` for static slides/talks, and avoid `XHigh` reasoning effort on multimodal video turns if approaching stream idle timeouts.
4. **Pre-Response Cleanup (sandboxed):**
   * After your final `read_file` call and before writing your final response, delete temporary `.mp4`/`.webm`/`.m4a`/audio files, split chunks, raw `.vtt`/`.srt` files, `*_storyboard.png`, and extracted scene `.png` frames/contact sheets from `<SCRATCH_DIR>`—keeping only `.info.json` and `.transcript.txt` for follow-up questions unless the user asks to keep the media.
