---
name: video-understanding
description: >-
  Use this skill whenever the user shares a YouTube URL, YouTube Shorts link,
  timestamped video link (?t= / #t=), or another yt-dlp-supported video site
  (Loom, Vimeo, Bilibili, Twitch VODs, etc.), or drops/references a local video,
  screen recording, or audio clip and asks to watch, understand, summarize,
  transcribe, extract slides/code/UI/whiteboard details from, or answer questions
  about it. Uses a tiered workflow (two-step metadata & single-track captions ->
  storyboard skim -> audio -> scene-change keyframes -> native video) paired
  with Antigravity's native read_file VideoOptions, AudioOptions, and ImageOptions.
---

# Video Understanding (Online Videos & Local Clips)

Use a tiered workflow so `read_file` provides native visual and audio understanding when visuals matter, without wasting bandwidth, tokens, or hitting `read_file`'s 100 MB size limit or 600-frame window.

* **Helper script:** [scripts/video_prep.py](./scripts/video_prep.py) (`<SKILL_DIR>/scripts/video_prep.py`)
* **Local media, escalation tiers & Two-Pass reading:** [references/workflows.md](./references/workflows.md)
* **Setup, sandbox boundaries & edge cases:** [references/troubleshooting.md](./references/troubleshooting.md)

## Core Constraints & Storage Hygiene

* **Scratch-only staging:** Stage all downloads/exports in `<SCRATCH_DIR>` (e.g., `<Artifact Directory Path>/scratch/video/`), never in the project workspace.
* **Namespace cache keys:** Use `<KEY>` = `%(extractor_key)s_%(id)s` for online media so numeric IDs never collide across platforms.
* **Session cache reuse:** Reuse existing `<KEY>.info.json`, `<KEY>.transcript.txt`, and `<KEY>.mp4`/`.m4a` across turns. Reuse `<KEY>_clip_<START>-<END>.mp4` only if its filename range covers the requested timestamps.
* **Pre-response cleanup (sandboxed):** Delete temporary `.mp4`/`.webm`/`.m4a`/audio files, split chunks, raw `.vtt`/`.srt` files, `*_storyboard.png`, and extracted scene `.png` frames/contact sheets from `<SCRATCH_DIR>` **after your final `read_file` call and before writing your final response**—keeping only tiny `.info.json` and `.transcript.txt` for follow-ups unless the user asks to keep media.
* **Hard `read_file` limits:** Max **100 MB** (target `<= 95 MB`); video `.mp4`/`.webm` (`VideoOptions`: 60 frames default, 600 max/call); audio `.mp3`/`.wav`/`.m4a`/`.aac`/`.ogg`/`.opus`/`.flac` (`AudioOptions`: up to 30 min / `1800000` ms/call).
* **No gate bypassing:** Never bypass CAPTCHA, anti-bot, DRM, sign-in, or paywall gates; report the block and stop.

## Sandbox Boundaries (Windows / PowerShell)

* **Sandboxed (`BypassSandbox: false`):** `video_prep.py` (`check`, `inspect-json`, `clean-vtt`, `extract-scenes`, `trim`, and `prepare-local` on workspace/scratch files), scratch cleanup, and WinGet `ffmpeg`/`ffprobe`/`deno`.
* **Requires `BypassSandbox: true`:** Networked `yt-dlp` commands, `video_prep.py storyboard` (fetches `i.ytimg.com` JPEGs), and `prepare-local`/`trim`/`extract-scenes` *only* when a local file outside workspace and scratch fails a sandboxed read (`read_file` itself reads ready `<= 95 MB` local files directly).
* **Clean invocations:** Call `yt-dlp` directly with literal arguments (no shell chaining, subshells, or variables), single-quote URLs in PowerShell (`'<URL>'`), and use `WaitMsBeforeAsync: 10000` + `NotificationTimeoutSeconds: 60` for networked `yt-dlp` calls.

## Workflow Routing

* **Local or user-dropped media:** Run `python "<SKILL_DIR>/scripts/video_prep.py" prepare-local "<INPUT_FILE>" --out-dir "<SCRATCH_DIR>"` (sandboxed). If `READY` (`<= 95 MB`), call `read_file` directly without pre-trimming; for `trim`, oversized splits, Tier 1.5, or Two-Pass `read_file`, see [references/workflows.md](./references/workflows.md).
* **Online URLs — guards & cache:**
  * **Playlist / channel URL:** Stop and ask which specific video(s) to analyze.
  * **Timestamped URL (`?t=`, `&t=`, `#t=`, `&start=`):** For a *specific moment* at `T`, jump straight to **Tier 2 — Option 2B** covering `max(0, T-15s)` to `T+45s` ([references/workflows.md](./references/workflows.md)); for whole-video questions, start at Tier 0.
  * **Lazy preflight:** Do **not** run `video_prep.py check` upfront on every new conversation—go straight to Step 0A, and run `check` (or `check --fast`) only on missing-tool or runtime errors.
  * **Session cache:** If `<SCRATCH_DIR>/<KEY>.info.json` exists, skip Step 0A and run `inspect-json`; if `<KEY>.transcript.txt` exists, read it directly.

## Tier 0 Fast Path (Metadata & Single-Track Captions)

1. **Step 0A — Fetch metadata JSON (`BypassSandbox: true`, `WaitMsBeforeAsync: 10000`, `NotificationTimeoutSeconds: 60`):**
   ```powershell
   yt-dlp --skip-download --no-playlist --write-info-json -o "<SCRATCH_DIR>/%(extractor_key)s_%(id)s.%(ext)s" '<URL>'
   ```
2. **Step 0B — Inspect metadata, peaks, storyboards, best subtitle & commands (sandboxed):**
   ```powershell
   python "<SKILL_DIR>/scripts/video_prep.py" inspect-json "<SCRATCH_DIR>/<KEY>.info.json"
   ```
   *(Pass `--lang <CODE>` only when a non-native subtitle language is requested. Stop immediately if `inspect-json` reports `ACTIVE LIVESTREAM` or `UPCOMING`.)*
3. **Step 0C — Fetch single selected subtitle (`BypassSandbox: true`, if selected and `<KEY>.transcript.txt` is not cached):**
   Run the exact `--load-info-json` single-track command printed by `inspect-json` (avoids re-scraping YouTube and HTTP 429; uses `--sub-format vtt/srt/best`; never use wildcards like `en.*`).
4. **Step 0D — Clean & read transcript (sandboxed):**
   ```powershell
   python "<SKILL_DIR>/scripts/video_prep.py" clean-vtt "<SCRATCH_DIR>/<KEY>.<EXACT_LANG>.<EXT>" --out "<SCRATCH_DIR>/<KEY>.transcript.txt" --print-if-under 15000 --remove-source
   ```
   *(Cleans `.vtt`/`.srt` into compact chapter-headed paragraphs via sibling `.info.json`, deletes the raw source file, and prints transcripts `<= 15000` chars to stdout—only call `read_file` on `<KEY>.transcript.txt` if it was not already printed. Pass `--raw-lines` to disable grouping.)*

## Tier Decision & Escalation

| Tier | When to Use | Primary Mechanism |
| :--- | :--- | :--- |
| **Tier 0** (Captions) | Purely speech/content tasks (summaries, Q&A, podcasts/talks) with clean subtitles. **Stop here.** | Steps 0A–0D above |
| **Tier 0.5** (Storyboard) | Quick visual structure/timeline skim on YouTube videos with storyboards before downloading video. | `video_prep.py storyboard` (`BypassSandbox: true`) + `ImageOptions` |
| **Tier 1** (Audio) | Missing/garbled captions, or tone, music, speaker emotion, and non-speech audio without visuals. | `inspect-json` Tier 1 command + `AudioOptions` |
| **Tier 1.5** (Keyframes) | Static slides, lectures, whiteboards, diagrams, burned-in text, or discrete coding steps. | `inspect-json` Tier 1.5 (sectioned if `> 150 MB`) + `extract-scenes --sample-fps 2.0 --contact-sheet` + `ImageOptions` |
| **Tier 2** (Native Video) | Motion, live UI demos, scrolling code, animations, physical actions, `?t=` moments, or explicit request. | Option 2A (full compact) or 2B (targeted clip) + Two-Pass `VideoOptions` |

See [references/workflows.md](./references/workflows.md) for Tier 0.5/1/1.5/2 execution details and the **Two-Pass `read_file` Strategy**.

## Tier 0 Honesty & Auto-Caption Guardrails

* **State your source:** Explicitly note when a summary or answer relies solely on Tier 0 auto-captions (ASR) rather than visual inspection.
* **Cross-check terms:** Verify proper nouns, names, APIs, and technical terms against the title, description preview, and chapters; never assert obvious ASR garbles as verified fact.
* **Handle deictic/visual moments honestly:** When a transcript leans on on-screen references ("look at this", "as shown here", gameplay, UI, or code demos), use **Tier 0.5 storyboard** (if available) to orient or explicitly offer targeted visual inspection (**Tier 1.5** / **Tier 2B**) rather than guessing what appeared on screen.
