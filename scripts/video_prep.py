#!/usr/bin/env python3
"""Helper utilities for the video-understanding Antigravity skill.

Pure Python standard library (3.9+). All subcommands except `storyboard` run locally and offline.
Subcommands:
  check           Check yt-dlp, ffmpeg, ffprobe, and JS runtime availability (parallel or --fast).
  inspect-json    Summarize a yt-dlp .info.json file, surface description/heatmap/storyboards,
                  detect livestreams/playlists, pick the single best subtitle track, report cached
                  files, estimate sizes, and print ready-to-run tiered yt-dlp commands.
  clean-vtt       Clean and deduplicate .vtt/.srt subtitles into chapter-headed paragraphs or raw lines.
  storyboard      Download and stitch YouTube storyboard JPEG sheets into a labeled overview PNG (Tier 0.5).
  prepare-local   Check, remux, stream-copy split, or transcode local media into <=95 MB parts.
  trim            Stream-copy trim a targeted [start, end] clip from a large local media file.
  extract-scenes  Extract timestamped scene-change PNG keyframes (and optional contact sheet).
  sample-frames   Extract PNG frames at explicit timestamps or fixed intervals (and optional contact sheet).
"""

from __future__ import annotations

import argparse
import concurrent.futures
import glob
import html
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Dict, List, Optional, Tuple

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

VIDEO_EXTS = {".mp4", ".webm"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".flac"}
ALL_MEDIA_AUDIO_ONLY_EXTS = AUDIO_EXTS | {".wma", ".aiff", ".aif"}
MP4_COMPAT_VCODECS = {"h264", "hevc"}
MP4_COMPAT_ACODECS = {"aac", "mp3"}
HARD_LIMIT_MB = 100.0
SAFE_SPLIT_CAP_MB = 95.0
DEFAULT_MAX_MB = 90.0
TIER15_LARGE_MB = 150.0
INFO_JSON_MAX_AGE_SEC = 4 * 3600
URL_EXPIRE_MIN_MARGIN_SEC = 600


def fmt_ts(seconds: Optional[float]) -> str:
    if seconds is None or seconds < 0:
        return "??:??"
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def fmt_ts_slug(seconds: Optional[float]) -> str:
    if seconds is None or seconds < 0:
        return "unknown"
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}h{m:02d}m{s:02d}s"
    return f"{m:02d}m{s:02d}s"


def fmt_mb(num_bytes: Optional[float]) -> str:
    if num_bytes is None:
        return "unknown"
    return f"{num_bytes / (1024 * 1024):.1f} MB"


def fmt_kb_or_mb(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.2f} MB"
    return f"{max(1, int(round(num_bytes / 1024)))} KB"


def parse_time_arg(raw: str) -> float:
    """Parse timestamps like '90', '90s', '1m30s', '1h2m3s', '01:30', or '01:02:15.5' into seconds."""
    s = raw.strip().lower()
    if not s:
        raise ValueError("Empty timestamp")
    # Plain float seconds or trailing 's'
    if re.fullmatch(r"\d+(?:\.\d+)?s?", s):
        return float(s.rstrip("s"))
    # Colon format: MM:SS or HH:MM:SS(.ms)
    if ":" in s:
        parts = s.split(":")
        if len(parts) not in (2, 3):
            raise ValueError(f"Invalid timestamp format: {raw!r}")
        nums = [float(p) for p in parts]
        if any(v < 0 for v in nums):
            raise ValueError(f"Negative timestamp not allowed: {raw!r}")
        if len(nums) == 2:
            return nums[0] * 60.0 + nums[1]
        return nums[0] * 3600.0 + nums[1] * 60.0 + nums[2]
    # HMS format: e.g. 1h2m30s, 2m15s
    m = re.fullmatch(r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s)?", s)
    if m and any(m.groups()):
        h = float(m.group(1) or 0)
        mins = float(m.group(2) or 0)
        sec = float(m.group(3) or 0)
        return h * 3600.0 + mins * 60.0 + sec
    raise ValueError(f"Invalid timestamp format: {raw!r} (use seconds, MM:SS, HH:MM:SS, or 1m30s)")


def find_binary(name: str) -> Tuple[Optional[str], bool]:
    """Return (resolved_path, on_path). Searches PATH first, then common Windows dirs."""
    found = shutil.which(name)
    if found:
        return found, True

    if os.name == "nt":
        exe = f"{name}.exe" if not name.lower().endswith(".exe") else name
        local_app = os.environ.get("LOCALAPPDATA", "")
        user_profile = os.environ.get("USERPROFILE", "")
        candidates: List[str] = []
        if local_app:
            candidates.append(os.path.join(local_app, "Microsoft", "WinGet", "Links", exe))
            winget_pkgs = os.path.join(local_app, "Microsoft", "WinGet", "Packages")
            if name in ("ffmpeg", "ffprobe"):
                candidates.extend(sorted(glob.glob(os.path.join(winget_pkgs, "*FFmpeg*", "*", "bin", exe)), reverse=True))
                candidates.extend(sorted(glob.glob(os.path.join(winget_pkgs, "*FFmpeg*", "bin", exe)), reverse=True))
                candidates.extend(sorted(glob.glob(os.path.join(winget_pkgs, "*FFmpeg*", exe)), reverse=True))
            elif name == "deno":
                candidates.extend(sorted(glob.glob(os.path.join(winget_pkgs, "*Deno*", exe)), reverse=True))
                candidates.extend(sorted(glob.glob(os.path.join(winget_pkgs, "*Deno*", "*", exe)), reverse=True))
            else:
                candidates.extend(sorted(glob.glob(os.path.join(winget_pkgs, "*", exe)), reverse=True))
                candidates.extend(sorted(glob.glob(os.path.join(winget_pkgs, "*", "*", exe)), reverse=True))
            candidates.extend(
                sorted(
                    glob.glob(
                        os.path.join(local_app, "Programs", "Python", "Python*", "Scripts", exe)
                    ),
                    reverse=True,
                )
            )
        if user_profile:
            candidates.append(os.path.join(user_profile, ".deno", "bin", exe))
            candidates.append(os.path.join(user_profile, "scoop", "shims", exe))
        for cand in candidates:
            if os.path.isfile(cand):
                return cand, False
    return None, False


def get_version(binary: str, args: List[str]) -> str:
    try:
        proc = subprocess.run(
            [binary, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        text = (proc.stdout or proc.stderr or "").strip()
        return text.splitlines()[0] if text else f"(exit {proc.returncode})"
    except Exception as exc:
        return f"(error: {exc})"


def ps_single_quote(s: str) -> str:
    """Wrap a string in PowerShell single quotes, escaping embedded single quotes."""
    return "'" + s.replace("'", "''") + "'"


def get_ytdlp_extra_flags() -> Tuple[List[str], Dict[str, str]]:
    """Return (extra_cli_flags, off_path_map) for yt-dlp when ffmpeg/deno/node live off-PATH."""
    extra_flags: List[str] = []
    off_path_found: Dict[str, str] = {}

    ff_path, ff_on_path = find_binary("ffmpeg")
    if ff_path and not ff_on_path:
        off_path_found["ffmpeg"] = ff_path
        ff_dir = str(Path(ff_path).parent)
        extra_flags.append(f'--ffmpeg-location "{ff_dir}"')

    deno_path, deno_on_path = find_binary("deno")
    if deno_path:
        if not deno_on_path:
            off_path_found["deno"] = deno_path
            extra_flags.append(f'--js-runtimes "deno:{deno_path}"')
    else:
        node_path, node_on_path = find_binary("node")
        if node_path:
            if node_on_path:
                extra_flags.append("--js-runtimes node")
            else:
                off_path_found["node"] = node_path
                extra_flags.append(f'--js-runtimes "node:{node_path}"')

    return extra_flags, off_path_found


def cmd_check(args: argparse.Namespace) -> int:
    tools = [
        ("yt-dlp", ["--version"]),
        ("ffmpeg", ["-version"]),
        ("ffprobe", ["-version"]),
        ("deno", ["--version"]),
        ("node", ["--version"]),
    ]
    fast = bool(getattr(args, "fast", False))
    missing_required: List[str] = []
    has_js = False
    off_path_found: Dict[str, str] = {}

    resolved: List[Tuple[str, List[str], Optional[str], bool]] = []
    for name, ver_args in tools:
        path, on_path = find_binary(name)
        resolved.append((name, ver_args, path, on_path))

    versions: Dict[str, str] = {}
    if not fast:
        to_probe = [(name, path, ver_args) for name, ver_args, path, _on_path in resolved if path]
        if to_probe:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(to_probe)) as pool:
                fut_map = {
                    pool.submit(get_version, path, ver_args): name
                    for name, path, ver_args in to_probe
                }
                for fut in concurrent.futures.as_completed(fut_map):
                    t_name = fut_map[fut]
                    try:
                        versions[t_name] = fut.result()
                    except Exception as exc:
                        versions[t_name] = f"(error: {exc})"

    print("Tool Status (fast):" if fast else "Tool Status:")
    for name, _ver_args, path, on_path in resolved:
        if path:
            loc_note = "on PATH" if on_path else "FOUND OFF-PATH"
            print(f"  [OK] {name:<8} ({loc_note}) -> {path}")
            if not fast:
                print(f"       version: {versions.get(name, '(unknown)')}")
            if not on_path:
                off_path_found[name] = path
            if name in ("deno", "node"):
                has_js = True
        else:
            status = "OPTIONAL" if name in ("deno", "node") else "MISSING"
            print(f"  [--] {name:<8} ({status})")
            if name in ("yt-dlp", "ffmpeg", "ffprobe"):
                missing_required.append(name)

    if not has_js:
        missing_required.append("deno (or node 20+)")

    extra_flags, _ = get_ytdlp_extra_flags()
    if off_path_found or extra_flags:
        if off_path_found:
            print("\nNote: Some tools were found outside the current session PATH:")
            for name, path in off_path_found.items():
                print(f"  - {name}: {path}")
        if extra_flags:
            print("  Extra yt-dlp flags (automatically baked into inspect-json commands):")
            print(f"    {' '.join(extra_flags)}")

    if missing_required:
        print("\nMissing prerequisites:", ", ".join(missing_required))
        print("Install on Windows:")
        print('  python -m pip install --upgrade "yt-dlp[default]"')
        print("  winget install -e --id DenoLand.Deno")
        print("  winget install -e --id Gyan.FFmpeg")
        return 1

    print("\nAll required tools are installed.")
    return 0


def estimate_format_bytes(fmt: Dict, duration: Optional[float]) -> Optional[float]:
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    if size:
        return float(size)
    tbr = fmt.get("tbr") or fmt.get("vbr") or fmt.get("abr")
    if tbr and duration:
        return float(tbr) * 1000.0 / 8.0 * float(duration)
    return None


def _filter_usable_subs(raw: Dict) -> Dict[str, List[Dict]]:
    usable: Dict[str, List[Dict]] = {}
    for lang, entries in (raw or {}).items():
        low = lang.lower()
        if low == "live_chat" or low.startswith("live_chat") or low == "danmaku" or low.startswith("danmaku"):
            continue
        if isinstance(entries, list) and len(entries) > 0:
            usable[lang] = entries
    return usable


def _is_auto_translated(entries: List[Dict]) -> bool:
    urls = [e.get("url", "") for e in entries if isinstance(e, dict) and e.get("url")]
    if not urls:
        return False
    return any("tlang=" in u for u in urls)


def _normalize_lang_base(lang: str) -> str:
    return re.split(r"[-_]", lang.strip().lower())[0]


def _lang_aliases(lang: str) -> List[str]:
    low = lang.strip().lower().replace("_", "-")
    base = _normalize_lang_base(low)
    aliases: List[str] = [low]
    if low in ("zh", "zh-cn", "zh-sg", "zh-hans", "zh-chs"):
        aliases.extend(["zh-hans", "zh-cn", "zh-sg", "zh", "zh-chs"])
    elif low in ("zh-tw", "zh-hk", "zh-mo", "zh-hant", "zh-cht"):
        aliases.extend(["zh-hant", "zh-tw", "zh-hk", "zh-mo", "zh-cht"])
    if base and base not in aliases:
        aliases.append(base)
    # Deduplicate preserving order
    seen = set()
    out: List[str] = []
    for a in aliases:
        if a and a not in seen:
            seen.add(a)
            out.append(a)
    return out


def _is_dubbed_format(fmt: Dict) -> bool:
    """Return True if a format appears to be a YouTube AI auto-dubbed audio track."""
    note = (fmt.get("format_note") or "").lower()
    if "dubbed" in note:
        return True
    sp = fmt.get("source_preference")
    if sp == -2:
        return True
    return False


def _is_valid_lang_code(lang: Optional[str]) -> bool:
    if not lang:
        return False
    low = lang.strip().lower()
    return bool(low) and low not in ("und", "zxx", "none", "unknown")


def _sort_orig_sub_keys(auto_subs: Dict[str, List[Dict]]) -> List[str]:
    """Sort `*-orig` automatic caption keys, preferring `variant=unified` over `variant=timing-optimized`."""
    orig_keys = [k for k in auto_subs if k.lower().endswith("-orig")]

    def _key_rank(k: str) -> Tuple[int, str]:
        entries = auto_subs.get(k) or []
        urls = [str(e.get("url", "")).lower() for e in entries if isinstance(e, dict) and e.get("url")]
        if any("variant=unified" in u for u in urls):
            prio = 0
        elif any("variant=timing-optimized" in u for u in urls):
            prio = 2
        else:
            prio = 1
        return (prio, k.lower())

    return sorted(orig_keys, key=_key_rank)


def _infer_native_lang(data: Dict, auto_subs: Dict[str, List[Dict]]) -> Tuple[Optional[str], Optional[str]]:
    raw_lang = (data.get("language") or "").strip()
    if _is_valid_lang_code(raw_lang):
        return raw_lang, "info.json"

    # 1. Inspect audio formats for original (non-dubbed) audio tracks
    orig_audio_candidates: List[Tuple[float, float, int, str]] = []
    for f in data.get("formats") or []:
        if not isinstance(f, dict):
            continue
        acodec = (f.get("acodec") or "").lower()
        if acodec in ("", "none"):
            continue
        if _is_dubbed_format(f):
            continue
        note = (f.get("format_note") or "").lower()
        if "original" not in note:
            continue
        f_lang = (f.get("language") or "").strip()
        if not _is_valid_lang_code(f_lang):
            continue
        lp = f.get("language_preference")
        sp = f.get("source_preference")
        lp_val = float(lp) if isinstance(lp, (int, float)) else 0.0
        sp_val = float(sp) if isinstance(sp, (int, float)) else 0.0
        is_audio_only = 1 if (f.get("vcodec") or "").lower() == "none" else 0
        orig_audio_candidates.append((lp_val, sp_val, is_audio_only, f_lang))

    if orig_audio_candidates:
        orig_audio_candidates.sort(key=lambda x: (-x[0], -x[1], -x[2], x[3].lower()))
        return orig_audio_candidates[0][3], "inferred from original audio track"

    # 2. Check automatic_captions *-orig keys (prefer variant=unified over variant=timing-optimized)
    orig_keys = _sort_orig_sub_keys(auto_subs)
    if orig_keys:
        inferred = orig_keys[0][:-5]
        if inferred:
            return inferred, "inferred from auto-captions (-orig)"

    # 3. Fallback to untranslated auto-captions
    untranslated = sorted(k for k, entries in auto_subs.items() if not _is_auto_translated(entries))
    if untranslated:
        # Prefer shortest untranslated key (e.g. 'en' over 'en-US')
        best = sorted(untranslated, key=lambda x: (len(x), x.lower()))[0]
        return best, "inferred from untranslated auto-captions"

    return None, None


def _match_subtitle_key(
    subs: Dict[str, List[Dict]],
    target_lang: str,
    is_auto: bool,
    prefer_orig: bool = True,
) -> Optional[str]:
    if not subs or not target_lang:
        return None

    aliases = _lang_aliases(target_lang)
    base = _normalize_lang_base(target_lang)

    def _search_pool(pool: Dict[str, List[Dict]]) -> Optional[str]:
        if not pool:
            return None
        low_map: Dict[str, str] = {}
        for k in sorted(pool.keys()):
            low_map.setdefault(k.lower(), k)

        # For auto-captions matching native audio, prefer <lang>-orig first
        if is_auto and prefer_orig:
            for a in aliases:
                cand = f"{a}-orig"
                if cand in low_map:
                    return low_map[cand]

        # Exact or script-alias match (e.g. zh-CN <-> zh-Hans, en-US <-> en)
        for a in aliases:
            if a in low_map:
                return low_map[a]

        # Also check <alias>-orig for manual subs (rare) or secondary auto
        for a in aliases:
            cand = f"{a}-orig"
            if cand in low_map:
                return low_map[cand]

        # Regional/script variant with the same base language (e.g. en -> en-US / en-GB),
        # while avoiding cross-language translation keys like en-de when possible.
        variant_candidates: List[str] = []
        for k in sorted(pool.keys()):
            kl = k.lower().replace("_", "-")
            if kl.startswith(base + "-"):
                suffix = kl[len(base) + 1 :]
                if suffix in ("orig", "us", "gb", "uk", "au", "ca", "hans", "hant", "cn", "tw", "hk", "br", "pt", "419", "es", "mx", "latn", "cyrl"):
                    variant_candidates.append(k)
                elif not is_auto:
                    variant_candidates.append(k)
        if variant_candidates:
            # Prefer -orig, then shortest
            variant_candidates.sort(key=lambda x: (0 if x.lower().endswith("-orig") else 1, len(x), x.lower()))
            return variant_candidates[0]
        return None

    if is_auto:
        untranslated_pool = {k: v for k, v in subs.items() if not _is_auto_translated(v)}
        found = _search_pool(untranslated_pool)
        if found:
            return found
    return _search_pool(subs)


def pick_best_subtitle(
    data: Dict,
    preferred_lang: Optional[str] = None,
) -> Tuple[Optional[Dict[str, str]], Optional[str], Optional[str], Optional[Dict[str, str]]]:
    """Select the single best subtitle track.

    Returns:
      (selected, native_lang, lang_source, alt_native_auto)
      where selected is None or dict(kind, lang, flag, reason).
    """
    manual = _filter_usable_subs(data.get("subtitles") or {})
    auto = _filter_usable_subs(data.get("automatic_captions") or {})
    native_lang, lang_source = _infer_native_lang(data, auto)
    target_lang = (preferred_lang or "").strip() or native_lang

    alt_native_auto: Optional[Dict[str, str]] = None
    if native_lang and auto:
        native_auto_key = _match_subtitle_key(auto, native_lang, is_auto=True, prefer_orig=True)
        if native_auto_key:
            alt_native_auto = {
                "kind": "auto-caption",
                "lang": native_auto_key,
                "flag": "--write-auto-subs",
            }

    # 1. Manual subtitle matching target language (highest priority)
    if target_lang and manual:
        m_key = _match_subtitle_key(manual, target_lang, is_auto=False)
        if m_key:
            why = (
                f"manual subtitle matching requested --lang '{preferred_lang}'"
                if preferred_lang
                else f"manual subtitle matching native language '{native_lang}'"
            )
            return (
                {"kind": "manual", "lang": m_key, "flag": "--write-subs", "reason": why},
                native_lang,
                lang_source,
                None,
            )

    # 2. If user explicitly requested --lang and manual didn't match, try auto for --lang
    if preferred_lang and auto:
        a_key = _match_subtitle_key(auto, preferred_lang, is_auto=True, prefer_orig=(preferred_lang == native_lang))
        if a_key:
            return (
                {
                    "kind": "auto-caption",
                    "lang": a_key,
                    "flag": "--write-auto-subs",
                    "reason": f"auto-caption matching requested --lang '{preferred_lang}' (no manual match)",
                },
                native_lang,
                lang_source,
                None,
            )

    # 3. Prefer available manual subtitle over auto-captions when no --lang override was given
    if manual and not preferred_lang:
        # Prefer English manual track if multiple non-native manual tracks exist, else first sorted
        chosen = _match_subtitle_key(manual, "en", is_auto=False)
        if not chosen:
            chosen = sorted(manual.keys(), key=lambda x: (len(x), x.lower()))[0]
        why = (
            f"manual subtitle (preferred over auto-captions; native language was '{native_lang}')"
            if native_lang
            else "manual subtitle (preferred over auto-captions)"
        )
        return (
            {"kind": "manual", "lang": chosen, "flag": "--write-subs", "reason": why},
            native_lang,
            lang_source,
            alt_native_auto,
        )

    # 4. Auto-caption matching native language
    if target_lang and auto:
        a_key = _match_subtitle_key(auto, target_lang, is_auto=True, prefer_orig=True)
        if a_key:
            return (
                {
                    "kind": "auto-caption",
                    "lang": a_key,
                    "flag": "--write-auto-subs",
                    "reason": f"original auto-caption matching native language '{target_lang}' (no manual subtitles)",
                },
                native_lang,
                lang_source,
                None,
            )

    # 5. Fallback to best untranslated / -orig auto-caption
    if auto:
        orig_keys = _sort_orig_sub_keys(auto)
        untrans_keys = sorted(k for k, v in auto.items() if not _is_auto_translated(v))
        chosen = (
            orig_keys[0]
            if orig_keys
            else (
                untrans_keys[0]
                if untrans_keys
                else (_match_subtitle_key(auto, "en", is_auto=True) or sorted(auto.keys())[0])
            )
        )
        return (
            {
                "kind": "auto-caption",
                "lang": chosen,
                "flag": "--write-auto-subs",
                "reason": "best available auto-caption (language metadata unspecified)",
            },
            native_lang,
            lang_source,
            None,
        )

    return None, native_lang, lang_source, None


def _estimate_audio_bytes(
    formats: List[Dict],
    duration: Optional[float],
    native_lang: Optional[str] = None,
) -> Optional[float]:
    """Estimate compact audio-only size in bytes, skipping dubbed-auto tracks when non-dubbed exists."""
    audio_fmts = [
        f
        for f in formats
        if isinstance(f, dict)
        and (f.get("vcodec") or "").lower() == "none"
        and (f.get("acodec") or "").lower() not in ("", "none")
        and estimate_format_bytes(f, duration) is not None
    ]
    if not audio_fmts:
        return None

    non_dubbed = [f for f in audio_fmts if not _is_dubbed_format(f)]
    pool = non_dubbed if non_dubbed else audio_fmts

    if native_lang:
        lang_base = _normalize_lang_base(native_lang)
        preferred_pool = [
            f
            for f in pool
            if "original" in (f.get("format_note") or "").lower()
            or (
                _is_valid_lang_code(f.get("language"))
                and _normalize_lang_base(str(f.get("language"))) == lang_base
            )
        ]
        if preferred_pool:
            pool = preferred_pool

    best_audio_bytes: Optional[float] = None
    best_aac_bytes: Optional[float] = None
    for f in pool:
        acodec = (f.get("acodec") or "").lower()
        est = estimate_format_bytes(f, duration)
        if est is None:
            continue
        abr = f.get("abr") or 0
        if acodec.startswith("mp4a"):
            if 48 <= abr <= 160 or best_aac_bytes is None:
                if best_aac_bytes is None or est < best_aac_bytes:
                    best_aac_bytes = est
        if 48 <= abr <= 160 or best_audio_bytes is None:
            if best_audio_bytes is None or est < best_audio_bytes * 2:
                best_audio_bytes = est
    return best_aac_bytes or best_audio_bytes


def _build_tier1_audio_selector(native_lang: Optional[str]) -> str:
    """Build Tier 1 audio-only yt-dlp -f selector preferring original-language audio."""
    lang_base = _normalize_lang_base(native_lang) if _is_valid_lang_code(native_lang) else ""
    if lang_base and re.fullmatch(r"[a-z0-9]+", lang_base):
        return (
            f"ba[acodec^=mp4a][format_note*=original]/"
            f"ba[acodec^=mp4a][language^={lang_base}]/"
            f"ba[acodec^=mp4a]/"
            f"ba[ext=m4a][language^={lang_base}]/"
            f"ba[ext=m4a]/"
            f"ba[language^={lang_base}]/ba"
        )
    return "ba[acodec^=mp4a][format_note*=original]/ba[acodec^=mp4a]/ba[ext=m4a]/ba"


def _build_tier2_av_selector(cap_h: int, native_lang: Optional[str]) -> str:
    """Build Tier 2 video+audio yt-dlp -f selector preferring H.264 + original-language AAC."""
    lang_base = _normalize_lang_base(native_lang) if _is_valid_lang_code(native_lang) else ""
    if lang_base and re.fullmatch(r"[a-z0-9]+", lang_base):
        return (
            f"bv*[height<={cap_h}][vcodec^=avc1]+ba[acodec^=mp4a][format_note*=original]/"
            f"bv*[height<={cap_h}][vcodec^=avc1]+ba[acodec^=mp4a][language^={lang_base}]/"
            f"bv*[height<={cap_h}][vcodec^=avc1]+ba[acodec^=mp4a]/"
            f"b[height<={cap_h}][vcodec^=avc1]/"
            f"bv*[height<={cap_h}][ext=mp4]+ba[ext=m4a][language^={lang_base}]/"
            f"bv*[height<={cap_h}][ext=mp4]+ba[ext=m4a]/"
            f"b[height<={cap_h}][ext=mp4]/"
            f"bv*[height<={cap_h}]+ba[language^={lang_base}]/"
            f"bv*[height<={cap_h}]+ba/"
            f"b[height<={cap_h}]/b"
        )
    return (
        f"bv*[height<={cap_h}][vcodec^=avc1]+ba[acodec^=mp4a][format_note*=original]/"
        f"bv*[height<={cap_h}][vcodec^=avc1]+ba[acodec^=mp4a]/"
        f"b[height<={cap_h}][vcodec^=avc1]/"
        f"bv*[height<={cap_h}][ext=mp4]+ba[ext=m4a]/"
        f"b[height<={cap_h}][ext=mp4]/"
        f"bv*[height<={cap_h}]+ba/"
        f"b[height<={cap_h}]/b"
    )


EXPIRE_PATH_RE = re.compile(r"/expire/(\d+)(?:/|$)")


def _extract_url_expire(url: str) -> Optional[int]:
    """Extract Unix `expire=` (YouTube) or `deadline=` (Bilibili) timestamp from a URL."""
    if not url:
        return None
    try:
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
        for key in ("expire", "deadline"):
            vals = qs.get(key)
            if vals and vals[0].isdigit():
                return int(vals[0])
        m = EXPIRE_PATH_RE.search(parsed.path)
        if m:
            return int(m.group(1))
    except Exception:
        return None
    return None


def _check_info_json_freshness(
    data: Dict,
    path: Optional[Path] = None,
    selected_sub: Optional[Dict[str, str]] = None,
    now: Optional[float] = None,
) -> Tuple[bool, str]:
    """Return (is_fresh, reason) deciding whether --load-info-json is safe to reuse."""
    now_ts = time.time() if now is None else float(now)

    epoch = data.get("epoch")
    age: Optional[float] = None
    if isinstance(epoch, (int, float)) and epoch > 0:
        age = now_ts - float(epoch)
    elif path is not None and path.is_file():
        try:
            age = now_ts - path.stat().st_mtime
        except OSError:
            age = None

    if age is not None and age >= INFO_JSON_MAX_AGE_SEC:
        return False, f"{age / 3600.0:.1f}h old (>= 4.0h)"

    # Inspect expire= timestamps in selected subtitle URLs and non-storyboard media URLs
    expires: List[int] = []
    if selected_sub:
        sub_lang = selected_sub.get("lang")
        sub_pool = (
            (data.get("subtitles") or {})
            if selected_sub.get("kind") == "manual"
            else (data.get("automatic_captions") or {})
        )
        for ent in (sub_pool.get(sub_lang) or []) if sub_lang else []:
            if isinstance(ent, dict) and ent.get("url"):
                exp = _extract_url_expire(str(ent["url"]))
                if exp is not None:
                    expires.append(exp)

    for f in data.get("formats") or []:
        if not isinstance(f, dict):
            continue
        if (f.get("format_note") or "").lower() == "storyboard":
            continue
        u = f.get("url")
        if u:
            exp = _extract_url_expire(str(u))
            if exp is not None:
                expires.append(exp)

    top_url = data.get("url")
    if isinstance(top_url, str) and top_url:
        exp = _extract_url_expire(top_url)
        if exp is not None:
            expires.append(exp)

    if expires:
        min_exp = min(expires)
        remaining = min_exp - now_ts
        if remaining <= URL_EXPIRE_MIN_MARGIN_SEC:
            if remaining <= 0:
                return False, "signed URLs expired"
            return False, f"signed URLs expire in {int(remaining // 60)}m (<= 10m)"
        age_note = f"{int(max(0.0, age) // 60)}m old, " if age is not None else ""
        return True, f"{age_note}URLs valid for ~{int(remaining // 60)}m"

    if age is not None:
        return True, f"{int(max(0.0, age) // 60)}m old (< 4h)"
    return False, "missing epoch timestamp"


DESC_URL_RE = re.compile(r"https?://[^\s<>\"'()]+")
DESC_TS_LINE_RE = re.compile(r"(?:^|\s|\[)(?:\d{1,2}:)?\d{1,2}:\d{2}(?:\]|\s|$|[-–—])")


def _format_tags(raw_tags: Optional[List], max_tags: int = 20) -> str:
    """Format up to max_tags non-empty tags as a compact comma-separated string."""
    if not isinstance(raw_tags, list):
        return ""
    seen = set()
    cleaned: List[str] = []
    for t in raw_tags:
        s = str(t).strip() if t is not None else ""
        if s and s not in seen:
            seen.add(s)
            cleaned.append(s)
    if not cleaned:
        return ""
    if len(cleaned) <= max_tags:
        return ", ".join(cleaned)
    extra = len(cleaned) - max_tags
    return f"{', '.join(cleaned[:max_tags])} ... (+{extra} more)"


def _format_description_preview(
    description: str,
    max_chars: int = 600,
) -> Tuple[str, List[str], List[str]]:
    """Collapse blank lines, return (~600 char preview, extra URLs, extra timestamp lines)."""
    if not description:
        return "", [], []
    raw_lines = description.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    compact_lines = [ln.strip() for ln in raw_lines if ln.strip()]
    compact = "\n".join(compact_lines)
    if not compact:
        return "", [], []
    if len(compact) <= max_chars:
        return compact, [], []

    cut = max_chars
    nl_pos = compact.rfind("\n", int(max_chars * 0.6), max_chars + 1)
    sp_pos = compact.rfind(" ", int(max_chars * 0.75), max_chars + 1)
    if nl_pos != -1:
        cut = nl_pos
    elif sp_pos != -1:
        cut = sp_pos

    preview = compact[:cut].rstrip() + "..."
    rest = compact[cut:]

    seen_urls = {u.rstrip(".,;:!?)") for u in DESC_URL_RE.findall(preview)}
    extra_urls: List[str] = []
    for u in DESC_URL_RE.findall(rest):
        clean_u = u.rstrip(".,;:!?)")
        if clean_u and clean_u not in seen_urls:
            seen_urls.add(clean_u)
            extra_urls.append(clean_u)
            if len(extra_urls) >= 10:
                break

    preview_line_set = set(preview.splitlines())
    extra_ts_lines: List[str] = []
    seen_ts: set = set()
    for ln in rest.splitlines():
        s = ln.strip()
        if s and s not in preview_line_set and s not in seen_ts and DESC_TS_LINE_RE.search(s):
            seen_ts.add(s)
            extra_ts_lines.append(s)
            if len(extra_ts_lines) >= 15:
                break

    return preview, extra_urls, extra_ts_lines


def _extract_heatmap_peaks(
    heatmap: List[Dict],
    max_peaks: int = 5,
    min_sep_sec: float = 15.0,
) -> List[Dict]:
    """Return top 3-5 local/distinct Most Replayed peaks sorted by value descending."""
    buckets: List[Dict] = []
    for item in heatmap or []:
        if not isinstance(item, dict):
            continue
        st = item.get("start_time")
        et = item.get("end_time")
        val = item.get("value")
        if isinstance(st, (int, float)) and isinstance(et, (int, float)) and isinstance(val, (int, float)):
            buckets.append({"start_time": float(st), "end_time": float(et), "value": float(val)})
    if not buckets:
        return []

    buckets.sort(key=lambda b: b["start_time"])
    total_span = max(0.0, buckets[-1]["end_time"] - buckets[0]["start_time"])
    sep = min(min_sep_sec, max(3.0, total_span * 0.08)) if total_span > 0 else min_sep_sec

    local_max: List[Dict] = []
    n = len(buckets)
    for i, b in enumerate(buckets):
        left_ok = i == 0 or b["value"] >= buckets[i - 1]["value"]
        right_ok = i == n - 1 or b["value"] >= buckets[i + 1]["value"]
        if left_ok and right_ok:
            local_max.append(b)

    def _midpoint(b: Dict) -> float:
        return 0.5 * (b["start_time"] + b["end_time"])

    selected: List[Dict] = []

    def _add_distinct(cands: List[Dict], limit: int) -> None:
        for cand in sorted(cands, key=lambda x: (-x["value"], x["start_time"])):
            if len(selected) >= limit:
                break
            mid = _midpoint(cand)
            if any(abs(mid - _midpoint(s)) < sep for s in selected):
                continue
            selected.append(cand)

    _add_distinct(local_max, max_peaks)
    if len(selected) < min(3, len(buckets)):
        _add_distinct(buckets, min(3, max_peaks))

    selected.sort(key=lambda x: (-x["value"], x["start_time"]))
    return selected[:max_peaks]


def _pick_best_storyboard_format(data: Dict) -> Optional[Dict]:
    """Pick the highest-resolution storyboard format (preferring sb0 / largest width*height with fragments)."""
    candidates: List[Dict] = []
    for f in data.get("formats") or []:
        if not isinstance(f, dict):
            continue
        note = (f.get("format_note") or "").lower()
        fid = str(f.get("format_id") or "").lower()
        if note != "storyboard" and not fid.startswith("sb"):
            continue
        frags = f.get("fragments")
        if not isinstance(frags, list):
            continue
        valid_frags = [fr for fr in frags if isinstance(fr, dict) and fr.get("url")]
        if not valid_frags:
            continue
        candidates.append(f)

    if not candidates:
        return None

    def _rank(f: Dict) -> Tuple[int, int, int]:
        w = int(f.get("width") or 0)
        h = int(f.get("height") or 0)
        is_sb0 = 1 if str(f.get("format_id") or "").lower() == "sb0" else 0
        n_frags = len([fr for fr in (f.get("fragments") or []) if isinstance(fr, dict) and fr.get("url")])
        return (w * h, is_sb0, n_frags)

    return max(candidates, key=_rank)


def _extract_dimensions(data: Dict) -> Tuple[Optional[int], Optional[int], bool]:
    """Determine (width, height, is_portrait) from info.json metadata or formats."""
    w = data.get("width")
    h = data.get("height")
    try:
        w = int(w) if w else None
        h = int(h) if h else None
    except (TypeError, ValueError):
        w, h = None, None

    if not (w and h and w > 0 and h > 0):
        best_area = 0
        for f in data.get("formats") or []:
            vcodec = (f.get("vcodec") or "").lower()
            if vcodec in ("", "none"):
                continue
            fw = f.get("width")
            fh = f.get("height")
            if isinstance(fw, (int, float)) and isinstance(fh, (int, float)) and fw > 0 and fh > 0:
                area = int(fw) * int(fh)
                if area > best_area:
                    best_area = area
                    w, h = int(fw), int(fh)

    if w and h and w > 0 and h > 0:
        return w, h, h > w

    ar = data.get("aspect_ratio")
    if isinstance(ar, (int, float)) and ar > 0:
        return None, None, float(ar) < 0.9

    return None, None, False


def _estimate_tier_formats(
    formats: List[Dict],
    duration: Optional[float],
    audio_est: Optional[float],
    tiers: List[int],
    video_only: bool = False,
) -> Dict[int, Optional[Tuple[int, int, float, str]]]:
    """Estimate best format size per height cap.

    Returns {target_h: (actual_w, actual_h, est_bytes, codec_tag) or None}.
    """
    results: Dict[int, Optional[Tuple[int, int, float, str]]] = {}
    for target_h in tiers:
        best_primary: Optional[Tuple[int, int, float, str]] = None
        best_secondary: Optional[Tuple[int, int, float, str]] = None
        best_fallback_avc: Optional[Tuple[int, int, float, str]] = None
        best_fallback_any: Optional[Tuple[int, int, float, str]] = None

        def _pick(
            cur: Optional[Tuple[int, int, float, str]],
            cand: Tuple[int, int, float, str],
        ) -> Tuple[int, int, float, str]:
            if cur is None:
                return cand
            if cand[1] > cur[1] or (cand[1] == cur[1] and cand[2] < cur[2]):
                return cand
            return cur

        for f in formats:
            h = f.get("height")
            w = int(f.get("width") or 0)
            vcodec = (f.get("vcodec") or "").lower()
            acodec = (f.get("acodec") or "none").lower()
            if not h or h > target_h or vcodec in ("", "none"):
                continue
            est = estimate_format_bytes(f, duration)
            if est is None:
                continue

            is_pure_vo = acodec in ("", "none")
            is_avc = vcodec.startswith("avc1") or vcodec == "h264"
            tag = "avc1" if is_avc else vcodec.split(".")[0]

            if video_only:
                cand = (w, int(h), est, tag)
                if is_pure_vo:
                    if is_avc:
                        best_primary = _pick(best_primary, cand)
                    else:
                        best_secondary = _pick(best_secondary, cand)
                else:
                    if is_avc:
                        best_fallback_avc = _pick(best_fallback_avc, cand)
                    else:
                        best_fallback_any = _pick(best_fallback_any, cand)
            else:
                total_est = est + (audio_est or ((duration or 0) * 12000)) if is_pure_vo else est
                cand = (w, int(h), total_est, tag)
                if is_avc:
                    best_primary = _pick(best_primary, cand)
                else:
                    best_secondary = _pick(best_secondary, cand)

        if video_only:
            results[target_h] = best_primary or best_secondary or best_fallback_avc or best_fallback_any
        else:
            results[target_h] = best_primary or best_secondary
    return results


def _fmt_res_tag(actual_w: int, actual_h: int, codec_tag: str) -> str:
    if actual_w > 0:
        return f"({actual_w}x{actual_h} {codec_tag})"
    return f"({actual_h}p {codec_tag})"


def cmd_inspect_json(args: argparse.Namespace) -> int:
    path = Path(args.json_path).resolve()
    if not path.is_file():
        print(f"Error: file not found: {path}", file=sys.stderr)
        return 1

    data = json.loads(path.read_text(encoding="utf-8", errors="replace"))

    # Guard against pure playlist / channel JSON files
    entry_type = (data.get("_type") or "").lower()
    if entry_type in ("playlist", "multi_video"):
        entries = data.get("entries") or []
        title = data.get("title") or "(untitled)"
        extractor_key = (data.get("extractor_key") or data.get("extractor") or "").strip()
        webpage_url = data.get("webpage_url") or data.get("original_url") or ""
        print(f"Title:       {title}")
        if extractor_key:
            print(f"Extractor:   {extractor_key}")
        if webpage_url:
            print(f"URL:         {webpage_url}")
        print(f"Entries:     {len(entries)}")
        for idx, ent in enumerate(entries[:10], start=1):
            if isinstance(ent, dict):
                e_title = ent.get("title") or "(untitled)"
                e_url = ent.get("webpage_url") or ent.get("url") or ent.get("id") or ""
                print(f"  {idx:02d}. {e_title} — {e_url}")
        if len(entries) > 10:
            print(f"  ... ({len(entries) - 10} more entries)")
        print(
            "\n[!] PLAYLIST / CHANNEL GUARD: This .info.json is a playlist or channel, not a single video.\n"
            "    STOP and ask the user which specific video(s) they want analyzed."
        )
        return 0

    duration = data.get("duration")
    title = data.get("title") or "(untitled)"
    uploader = data.get("channel") or data.get("uploader") or "(unknown)"
    upload_date = data.get("upload_date") or "(unknown)"
    extractor_key = (data.get("extractor_key") or "").strip()
    vid_id = (data.get("id") or "").strip()
    file_stem = path.name[:-len(".info.json")] if path.name.endswith(".info.json") else path.stem
    cache_key = f"{extractor_key}_{vid_id}" if (extractor_key and vid_id) else (vid_id or file_stem)
    webpage_url = data.get("webpage_url") or data.get("original_url") or ""
    is_live = bool(data.get("is_live"))
    live_status = data.get("live_status") or ("is_live" if is_live else "not_live")

    src_w, src_h, is_portrait = _extract_dimensions(data)
    selected_sub, native_lang, lang_source, alt_native_auto = pick_best_subtitle(
        data, preferred_lang=args.lang
    )

    extra_flags, _ = get_ytdlp_extra_flags()
    extra_str = (" " + " ".join(extra_flags)) if extra_flags else ""

    print(f"Title:       {title}")
    print(f"Cache Key:   {cache_key}")
    if extractor_key or vid_id:
        print(f"Source ID:   {vid_id or '(unknown)'} (extractor: {extractor_key or 'unknown'})")
    print(f"Channel:     {uploader}")
    print(f"Upload Date: {upload_date}")
    print(f"Duration:    {fmt_ts(duration)} ({duration} s)" if duration else "Duration:    unknown")
    if src_w and src_h:
        orient = "portrait / Shorts" if is_portrait else ("square" if src_w == src_h else "landscape")
        print(f"Resolution:  {src_w}x{src_h} ({orient})")
    elif is_portrait:
        print("Resolution:  portrait / Shorts (aspect_ratio < 0.9)")
    if native_lang:
        print(f"Language:    {native_lang} ({lang_source})")
    else:
        print("Language:    unspecified")

    if is_live or live_status == "is_live":
        print("Live Status: ACTIVE LIVESTREAM (is_live=True)")
    elif live_status == "is_upcoming":
        print("Live Status: UPCOMING (live_status=is_upcoming)")
    elif live_status == "was_live":
        print("Live Status: archived VOD (was_live)")
    else:
        print(f"Live Status: {live_status}")

    if webpage_url:
        print(f"URL:         {webpage_url}")

    tags_line = _format_tags(data.get("tags"), max_tags=20)
    if tags_line:
        print(f"Tags:        {tags_line}")

    is_fresh, fresh_note = _check_info_json_freshness(data, path=path, selected_sub=selected_sub)
    if is_fresh:
        print(f"Metadata:    FRESH ({fresh_note}) — commands below use --load-info-json to reuse cached metadata")
    else:
        print(f"Metadata:    STALE ({fresh_note}) — commands below use live URL (re-run Step 0A to refresh)")

    if extra_flags:
        print(f"Tool Flags:  {' '.join(extra_flags)} (baked into commands below)")

    # Check cached sibling files in the same scratch directory
    prefixes = {p for p in (cache_key, file_stem) if p}
    if prefixes and path.parent.is_dir():
        cached: List[Path] = []
        for item in sorted(path.parent.iterdir()):
            if item.resolve() == path:
                continue
            if any(item.name.startswith(p + ".") or item.name.startswith(p + "_") for p in prefixes):
                cached.append(item)
        if cached:
            print("\nCached Files in Scratch (reuse instead of re-downloading):")
            for item in cached:
                if item.is_file():
                    print(f"  - {item.name} ({fmt_kb_or_mb(item.stat().st_size)})")
                else:
                    print(f"  - {item.name}/ (dir)")

    if is_live or live_status == "is_live":
        print(
            "\n[!] LIVESTREAM GUARD: This URL is an active livestream (is_live=True).\n"
            "    STOP immediately — do NOT run downloads (they will hang indefinitely).\n"
            "    Report the status to the user and wait until the stream archives as a VOD."
        )
        return 0

    if live_status == "is_upcoming":
        print(
            "\n[!] UPCOMING GUARD: This URL is an upcoming premiere/livestream (live_status=is_upcoming).\n"
            "    STOP immediately — media is not available yet. Report the status to the user."
        )
        return 0

    description = (data.get("description") or "").strip()
    if description:
        desc_preview, extra_urls, extra_ts_lines = _format_description_preview(description, max_chars=600)
        if desc_preview:
            print("\nDescription:")
            for ln in desc_preview.splitlines():
                print(f"  {ln}")
            if extra_ts_lines:
                print("  Additional timestamps in description:")
                for ln in extra_ts_lines:
                    print(f"    {ln}")
            if extra_urls:
                print("  Additional URLs in description:")
                for u in extra_urls:
                    print(f"    {u}")

    heatmap = data.get("heatmap") or []
    if heatmap:
        peaks = _extract_heatmap_peaks(heatmap, max_peaks=5)
        if peaks:
            print("\nMost Replayed Peaks:")
            for pk in peaks:
                print(f"  [{fmt_ts(pk['start_time'])} - {fmt_ts(pk['end_time'])}] (score={pk['value']:.2f})")

    sb_fmt = _pick_best_storyboard_format(data)
    if sb_fmt:
        sb_id = sb_fmt.get("format_id") or "sb"
        sb_w = sb_fmt.get("width")
        sb_h = sb_fmt.get("height")
        sb_rows = sb_fmt.get("rows")
        sb_cols = sb_fmt.get("columns")
        sb_sheets = len([fr for fr in (sb_fmt.get("fragments") or []) if isinstance(fr, dict) and fr.get("url")])
        res_str = f"{sb_w}x{sb_h}" if (sb_w and sb_h) else "unknown res"
        grid_str = f", {sb_cols}x{sb_rows} grid/sheet" if (sb_cols and sb_rows) else ""
        script_path = Path(__file__).resolve()
        print(f"\nStoryboards: {sb_id} ({res_str}{grid_str}), {sb_sheets} sheet(s) — Tier 0.5 visual skim available")
        print(f'  Command:   python "{script_path}" storyboard "{path}" --out-dir "{path.parent}"')

    chapters = data.get("chapters") or []
    if chapters:
        print(f"\nChapters ({len(chapters)}):")
        for ch in chapters[:40]:
            st = fmt_ts(ch.get("start_time"))
            et = fmt_ts(ch.get("end_time"))
            print(f"  [{st} - {et}] {ch.get('title', '')}")
        if len(chapters) > 40:
            print(f"  ... ({len(chapters) - 40} more chapters)")

    manual_subs = _filter_usable_subs(data.get("subtitles") or {})
    auto_subs = _filter_usable_subs(data.get("automatic_captions") or {})
    manual_langs = sorted(manual_subs.keys())
    auto_langs = sorted(auto_subs.keys())
    untrans_auto = sorted(k for k, v in auto_subs.items() if not _is_auto_translated(v))

    url_q = ps_single_quote(webpage_url) if webpage_url else "'<URL>'"
    source_arg = f'--load-info-json "{path}"' if is_fresh else url_q
    out_tmpl = str(path.parent / "%(extractor_key)s_%(id)s.%(ext)s")
    match_filter = '--match-filter "!is_live & !is_upcoming"'

    print("\nSubtitles:")
    print(f"  Manual ({len(manual_langs)}): {', '.join(manual_langs[:15]) or 'none'}")
    auto_preview = untrans_auto[:10] if untrans_auto else auto_langs[:10]
    auto_label = "original/untranslated" if untrans_auto else "sample"
    print(
        f"  Auto   ({len(auto_langs)} total; {auto_label}): {', '.join(auto_preview) or 'none'}"
    )

    print("\nRecommended Subtitle Fetch (Step 0C — single track, avoids HTTP 429):")
    if selected_sub:
        sub_flag = selected_sub["flag"]
        sub_lang = selected_sub["lang"]
        sub_pool = manual_subs if selected_sub["kind"] == "manual" else auto_subs
        sub_exts = {
            str(e.get("ext", "")).lower()
            for e in (sub_pool.get(sub_lang) or [])
            if isinstance(e, dict) and e.get("ext")
        }
        if "vtt" in sub_exts:
            expected_sub = f'{path.parent / f"{cache_key}.{sub_lang}.vtt"} (or .srt if unavailable)'
        elif "srt" in sub_exts:
            expected_sub = f'{path.parent / f"{cache_key}.{sub_lang}.srt"} (or .vtt)'
        else:
            expected_sub = f'{path.parent / f"{cache_key}.{sub_lang}.<vtt|srt>"}'
        print(f"  Selected: {sub_lang} ({selected_sub['kind']}) — {selected_sub['reason']}")
        print(f'  Flags:    {sub_flag} --sub-langs "{sub_lang}"')
        print(
            f'  Command:  yt-dlp --skip-download --no-playlist{extra_str} {sub_flag} --sub-langs "{sub_lang}" '
            f'--sub-format vtt/srt/best -o "{out_tmpl}" {source_arg}'
        )
        print(
            f'  Expected: {expected_sub} -> {path.parent / f"{cache_key}.transcript.txt"}'
        )
        if alt_native_auto:
            print(
                f'  Alt native auto-caption: {alt_native_auto["flag"]} --sub-langs "{alt_native_auto["lang"]}"'
            )
    else:
        print("  Selected: none (no usable subtitles; proceed to Tier 1 audio, Tier 1.5 keyframes, or Tier 2 video)")

    formats = data.get("formats") or []
    audio_est = _estimate_audio_bytes(formats, duration, native_lang=native_lang)

    if is_portrait:
        tiers = [640, 854, 1280, 1920]
        cap_2a_low, cap_2a_high = 640, 854
        cap_15_low, cap_15_high = 1280, 1920
        cap_2b = 1280
    else:
        tiers = [360, 480, 720, 1080]
        cap_2a_low, cap_2a_high = 360, 480
        cap_15_low, cap_15_high = 720, 1080
        cap_2b = 720

    tier_estimates = _estimate_tier_formats(formats, duration, audio_est, tiers, video_only=False)
    vo_estimates = _estimate_tier_formats(formats, duration, audio_est, [cap_15_low, cap_15_high], video_only=True)

    orient_header = "portrait/Shorts caps; " if is_portrait else ""
    print(f"\nEstimated Download Sizes ({orient_header}H.264/AAC preferred; read_file hard cap = 100 MB):")
    print(f"  Audio-only: {fmt_mb(audio_est)}")
    for target_h in tiers:
        item = tier_estimates[target_h]
        vo_suffix = ""
        if target_h in vo_estimates and vo_estimates[target_h] is not None:
            vo_suffix = f" | video-only: {fmt_mb(vo_estimates[target_h][2])}"
        if item is not None:
            actual_w, actual_h, est, codec_tag = item
            flag = " [FITS < 95 MB]" if est <= 95 * 1024 * 1024 else " [OVER 95 MB -> clip or split]"
            res_note = f" {_fmt_res_tag(actual_w, actual_h, codec_tag)}"
            print(f"  <={target_h:>4}p:    {fmt_mb(est)}{res_note}{flag}{vo_suffix}")
        else:
            print(f"  <={target_h:>4}p:    unknown{vo_suffix}")

    # Select optimal caps for Tier 1.5 (video-only) and Tier 2 Option 2A
    safe_cap_bytes = SAFE_SPLIT_CAP_MB * 1024 * 1024
    est_high = tier_estimates[cap_2a_high][2] if tier_estimates.get(cap_2a_high) else None
    est_low = tier_estimates[cap_2a_low][2] if tier_estimates.get(cap_2a_low) else None
    if est_high is not None and est_high <= safe_cap_bytes:
        cap_2a = cap_2a_high
        cap_2a_fits = True
    elif est_low is not None and est_low <= safe_cap_bytes:
        cap_2a = cap_2a_low
        cap_2a_fits = True
    elif est_high is None:
        cap_2a = cap_2a_low if (duration is not None and duration > 1200) else cap_2a_high
        cap_2a_fits = None
    else:
        cap_2a = cap_2a_low
        cap_2a_fits = False

    vo_high = vo_estimates[cap_15_high][2] if vo_estimates.get(cap_15_high) else None
    if vo_high is not None and vo_high <= safe_cap_bytes:
        cap_15 = cap_15_high
    elif vo_high is None and duration is not None and duration <= 300:
        cap_15 = cap_15_high
    else:
        cap_15 = cap_15_low

    vo_selected_est = vo_estimates[cap_15][2] if vo_estimates.get(cap_15) else None
    t15_is_large = vo_selected_est is not None and vo_selected_est > TIER15_LARGE_MB * 1024 * 1024
    t15_size_str = f"~{fmt_mb(vo_selected_est)}" if vo_selected_est is not None else "size unknown"
    t15_large_tag = " [LARGE — prefer sectioned Tier 1.5 or Tier 0.5 storyboard]" if t15_is_large else ""

    fmt_t1 = _build_tier1_audio_selector(native_lang)
    fmt_t15 = (
        f"bv*[height<={cap_15}][vcodec^=avc1]/"
        f"bv*[height<={cap_15}][ext=mp4]/"
        f"bv*[height<={cap_15}]/"
        f"b[height<={cap_15}][vcodec^=avc1]/"
        f"b[height<={cap_15}][ext=mp4]/"
        f"b[height<={cap_15}]/b"
    )
    fmt_2a = _build_tier2_av_selector(cap_2a, native_lang)
    fmt_2b = _build_tier2_av_selector(cap_2b, native_lang)

    clip_end_sec = int(min(180, math.ceil(duration))) if (duration and duration > 0) else 180
    sec_range = f"*{fmt_ts(0)}-{fmt_ts(clip_end_sec)}"
    slug_range = f"{fmt_ts_slug(0)}-{fmt_ts_slug(clip_end_sec)}"
    clip_tmpl = str(path.parent / f"%(extractor_key)s_%(id)s_clip_{slug_range}.mp4")
    t15_clip_tmpl = str(path.parent / f"%(extractor_key)s_%(id)s_vo_{slug_range}.mp4")

    reuse_hdr = "; reuses cached .info.json" if is_fresh else ""
    print(f"\nReady-to-Run Download Commands (network; BypassSandbox: true{reuse_hdr}):")
    print(f"  Tier 1 (Audio-Only, m4a 64K -> {cache_key}.m4a):")
    print(
        f'    yt-dlp --no-playlist {match_filter}{extra_str} -f "{fmt_t1}" '
        f'-x --audio-format m4a --audio-quality 64K -o "{out_tmpl}" {source_arg}'
    )
    print(
        f"  Tier 1.5 (Video-Only <={cap_15}p, {t15_size_str}, for extract-scenes -> {cache_key}.mp4; "
        f"silent — use ContentLayers=['frames'] if read directly){t15_large_tag}:"
    )
    print(
        f'    yt-dlp --no-playlist {match_filter}{extra_str} -f "{fmt_t15}" '
        f'--remux-video mp4 -o "{out_tmpl}" {source_arg}'
    )
    if t15_is_large:
        print(
            f"  Tier 1.5 Sectioned (Video-Only clip <={cap_15}p; adjust range in both "
            "--download-sections and _vo_<START>-<END>.mp4):"
        )
        print(
            f'    yt-dlp --no-playlist {match_filter}{extra_str} --download-sections "{sec_range}" '
            f'--force-keyframes-at-cuts -f "{fmt_t15}" --remux-video mp4 -o "{t15_clip_tmpl}" {source_arg}'
        )
    opt_2a_note = ""
    if cap_2a_fits is False:
        opt_2a_note = " [OVER 95 MB — prefer Option 2B or split with prepare-local]"
    print(f"  Tier 2 Option 2A (Full compact video <={cap_2a}p -> {cache_key}.mp4){opt_2a_note}:")
    print(
        f'    yt-dlp --no-playlist {match_filter}{extra_str} -f "{fmt_2a}" '
        f'--merge-output-format mp4 --remux-video mp4 -o "{out_tmpl}" {source_arg}'
    )
    print(
        f"  Tier 2 Option 2B (Targeted high-res clip <={cap_2b}p; adjust range in both "
        "--download-sections and _clip_<START>-<END>.mp4):"
    )
    print(
        f'    yt-dlp --no-playlist {match_filter}{extra_str} --download-sections "{sec_range}" '
        f'--force-keyframes-at-cuts -f "{fmt_2b}" --merge-output-format mp4 -o "{clip_tmpl}" {source_arg}'
    )

    audio_calls: Optional[int] = None
    if duration and duration > 0:
        audio_calls = max(1, int(math.ceil(float(duration) / 1800.0)))

    print("\nRecommendation:")
    if selected_sub is None:
        audio_size_str = f"~{fmt_mb(audio_est)}" if audio_est is not None else "size unknown"
        if audio_calls == 1:
            audio_fit_str = f"fits in 1 read_file AudioOptions call ({fmt_ts(duration)} <= 30 min)"
        elif audio_calls and audio_calls > 1:
            audio_fit_str = f"needs {audio_calls} read_file AudioOptions calls (max 30 min/call)"
        else:
            audio_fit_str = "read with AudioOptions (max 30 min/call)"
        print(
            f"  - No usable captions: start with Tier 1 Audio-Only ({audio_size_str}; {audio_fit_str}) "
            "for general summaries or speech Q&A."
        )
        if cap_2a_fits is True:
            print(
                f"  - Escalate to visuals only if charts/slides/UI matter: use Tier 1.5 (<={cap_15}p video-only + "
                f"extract-scenes/sample-frames) or Tier 2 Option 2A (full <={cap_2a}p H.264 .mp4 fits under 95 MB)."
            )
        elif cap_2a_fits is False:
            print(
                f"  - Escalate to visuals only if charts/slides/UI matter: full video exceeds 95 MB even at <={cap_2a}p "
                f"— use Tier 1.5 (<={cap_15}p video-only + extract-scenes/sample-frames) or Option 2B (--download-sections) "
                "for targeted ranges (or stream-copy split with prepare-local)."
            )
        else:
            print(
                f"  - Escalate to visuals only if charts/slides/UI matter: video size unknown — use Tier 1.5 "
                f"(<={cap_15}p video-only + extract-scenes/sample-frames), Option 2A (<={cap_2a}p), or Option 2B (<={cap_2b}p)."
            )
    elif cap_2a_fits is True:
        print(
            f"  - Full <={cap_2a}p H.264 .mp4 fits safely under 95 MB for Tier 2 Option 2A; "
            f"use Tier 1.5 (<={cap_15}p video-only) for crisp slides/code keyframes."
        )
    elif cap_2a_fits is False:
        print(
            "  - Full video exceeds 95 MB even at compact cap: start with Tier 0 captions or Tier 1 audio, "
            f"then use Tier 1.5 (<={cap_15}p video-only) or Option 2B (--download-sections) for visual ranges "
            "(or stream-copy split with prepare-local)."
        )
    else:
        print(
            f"  - Size unknown from metadata: start with Tier 0 captions or Tier 1 audio; "
            f"use Option 2A (<={cap_2a}p) for full video or Option 2B (<={cap_2b}p) for targeted moments."
        )

    if duration and duration > 0:
        dur_ms = int(round(float(duration) * 1000))
        if audio_calls == 1:
            print(
                f"  - Audio window guide: {fmt_ts(duration)} fits in 1 read_file AudioOptions call "
                f"(max 30 min / 1800000 ms per call; StartTime=0, EndTime={dur_ms})."
            )
        else:
            print(
                f"  - Audio window guide: {fmt_ts(duration)} needs {audio_calls} read_file AudioOptions calls "
                "(max 30 min / 1800000 ms per call)."
            )
        print(
            f"  - Skim window guide: at 0.2 FPS (1 frame/5s), {fmt_ts(duration)} = "
            f"{max(1, int(math.ceil(duration * 0.2)))} frames (max 600 frames/call = 50 min)."
        )
    return 0


TS_RE = re.compile(
    r"^(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{3})"
)
INLINE_TS_RE = re.compile(r"<(?:(\d{1,2}):)?(\d{2}):(\d{2})[.,](\d{3})>")
TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


def parse_vtt_seconds(h: Optional[str], m: str, s: str) -> int:
    return (int(h) if h else 0) * 3600 + int(m) * 60 + int(s)


def parse_vtt_float_seconds(h: Optional[str], m: str, s: str, ms: str) -> float:
    return (int(h) if h else 0) * 3600.0 + int(m) * 60.0 + int(s) + int(ms) / 1000.0


def parse_subtitle_cues(raw_text: str) -> List[Tuple[float, float, str]]:
    """Parse VTT/SRT cues and deduplicate YouTube rolling caption overlap.

    Returns list of (start_sec, effective_end_sec, text).
    """
    text = raw_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    out: List[Tuple[float, float, str]] = []
    prev_text = ""
    prev_raw_end: Optional[float] = None
    prev_eff_end: Optional[float] = None
    last_had_inline_ts = False
    last_raw_dur = 0.0
    saw_blank_cue = False
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i].strip()
        m = TS_RE.match(line)
        if not m:
            i += 1
            continue

        start_sec = parse_vtt_float_seconds(m.group(1), m.group(2), m.group(3), m.group(4))
        end_sec = parse_vtt_float_seconds(m.group(5), m.group(6), m.group(7), m.group(8))
        i += 1
        cue_lines: List[str] = []
        inline_ts_vals: List[float] = []

        # Per WebVTT spec, terminate a cue block ONLY on a truly empty line (""),
        # or on a malformed next timestamp / unseparated SRT index line.
        # Skip whitespace-only lines (e.g. YouTube's single-space " " placeholder) inside the cue.
        while i < n and lines[i] != "":
            raw_ln = lines[i]
            stripped = raw_ln.strip()
            if TS_RE.match(stripped):
                break
            if stripped.isdigit() and (i + 1) < n and TS_RE.match(lines[i + 1].strip()):
                break
            if not stripped:
                i += 1
                continue

            for im in INLINE_TS_RE.finditer(raw_ln):
                inline_ts_vals.append(
                    parse_vtt_float_seconds(im.group(1), im.group(2), im.group(3), im.group(4))
                )
            cleaned = TAG_RE.sub("", raw_ln)
            cleaned = html.unescape(cleaned)
            cleaned = WS_RE.sub(" ", cleaned).strip()
            if cleaned:
                cue_lines.append(cleaned)
            i += 1

        if not cue_lines:
            # Blank-flush cue (common in YouTube VTT right after silence)
            saw_blank_cue = True
            if out and not last_had_inline_ts and last_raw_dur >= 5.0:
                p_start, p_end, p_txt = out[-1]
                if len(p_txt) <= 40:
                    clamped = min(p_end, p_start + max(1.5, len(p_txt) / 12.0))
                    out[-1] = (p_start, clamped, p_txt)
                    prev_eff_end = clamped
            continue

        # Reset prev_text across real silence gaps >= 5s so legitimate repeated phrases survive
        if prev_raw_end is not None:
            raw_gap = start_sec - prev_raw_end
            eff_gap = (start_sec - prev_eff_end) if prev_eff_end is not None else raw_gap
            if raw_gap >= 5.0 or (saw_blank_cue and eff_gap >= 5.0):
                prev_text = ""

        filtered: List[str] = []
        for cl in cue_lines:
            if prev_text and (cl == prev_text or prev_text.endswith(cl)):
                continue
            if filtered and cl == filtered[-1]:
                continue
            filtered.append(cl)

        if not filtered:
            continue

        joined = " ".join(filtered).strip()
        if not joined or joined == prev_text:
            continue

        if inline_ts_vals:
            eff_end = min(end_sec, max(inline_ts_vals) + 0.5)
            eff_end = max(eff_end, start_sec)
        else:
            eff_end = max(end_sec, start_sec)

        if prev_text and joined.startswith(prev_text):
            delta = joined[len(prev_text):].strip()
            if not delta:
                continue
            out.append((start_sec, eff_end, delta))
            prev_text = joined
        else:
            out.append((start_sec, eff_end, joined))
            prev_text = filtered[-1]

        prev_raw_end = end_sec
        prev_eff_end = eff_end
        last_had_inline_ts = bool(inline_ts_vals)
        last_raw_dur = max(0.0, end_sec - start_sec)
        saw_blank_cue = False

    return out


def clean_vtt_text(raw_text: str) -> List[Tuple[str, str]]:
    """Parse VTT/SRT cues and deduplicate YouTube's rolling caption overlap."""
    return [(fmt_ts(int(start_sec)), txt) for start_sec, _eff_end, txt in parse_subtitle_cues(raw_text)]


def _find_sibling_info_json(sub_path: Path) -> Optional[Path]:
    """Auto-detect a sibling <KEY>.info.json next to a downloaded subtitle file."""
    stem1 = sub_path.stem
    candidates: List[Path] = [sub_path.with_name(f"{stem1}.info.json")]
    if "." in stem1:
        base = stem1.rsplit(".", 1)[0]
        if base:
            candidates.append(sub_path.with_name(f"{base}.info.json"))
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _normalize_chapters(raw_chapters: Optional[List[Dict]]) -> List[Dict]:
    norm: List[Dict] = []
    for idx, ch in enumerate(raw_chapters or [], start=1):
        if not isinstance(ch, dict):
            continue
        st = ch.get("start_time")
        if not isinstance(st, (int, float)):
            continue
        et = ch.get("end_time")
        norm.append(
            {
                "start_time": float(st),
                "end_time": float(et) if isinstance(et, (int, float)) else None,
                "title": (ch.get("title") or "").strip() or f"Chapter {idx}",
            }
        )
    norm.sort(key=lambda c: c["start_time"])
    for idx in range(len(norm) - 1):
        if norm[idx]["end_time"] is None:
            norm[idx]["end_time"] = norm[idx + 1]["start_time"]
    return norm


def _chapter_index_for_time(t: float, chapters: List[Dict]) -> Optional[int]:
    chosen: Optional[int] = None
    for idx, ch in enumerate(chapters):
        if ch["start_time"] <= t + 0.001:
            chosen = idx
        else:
            break
    return chosen


def format_transcript_paragraphs(
    cues: List[Tuple[float, float, str]],
    chapters: Optional[List[Dict]] = None,
    max_para_sec: float = 30.0,
    max_para_chars: int = 400,
    gap_break_sec: float = 3.0,
) -> str:
    """Group consecutive short cues into compact paragraphs with optional chapter headers."""
    if not cues:
        return ""

    norm_chapters = _normalize_chapters(chapters)
    out_lines: List[str] = []

    cur_ch_idx: Optional[int] = None
    para_start: Optional[float] = None
    para_parts: List[str] = []
    para_len = 0
    prev_eff_end: Optional[float] = None

    def _flush_para() -> None:
        nonlocal para_start, para_parts, para_len
        if para_parts and para_start is not None:
            out_lines.append(f"[{fmt_ts(int(para_start))}] {' '.join(para_parts)}")
        para_start = None
        para_parts = []
        para_len = 0

    for start_sec, eff_end_sec, txt in cues:
        ch_idx = _chapter_index_for_time(start_sec, norm_chapters) if norm_chapters else None

        chapter_changed = norm_chapters and (ch_idx != cur_ch_idx)
        gap_break = prev_eff_end is not None and (start_sec - prev_eff_end) >= gap_break_sec
        speaker_change = txt.lstrip().startswith(">>")

        elapsed = (start_sec - para_start) if para_start is not None else 0.0
        projected_len = (para_len + 1 + len(txt)) if para_parts else len(txt)
        ends_sentence = bool(para_parts) and para_parts[-1][-1:] in (".", "?", "!")
        soft_cap = ends_sentence and (elapsed >= max_para_sec * 0.8 or para_len >= int(max_para_chars * 0.75))
        hard_cap = bool(para_parts) and (elapsed >= max_para_sec or projected_len > max_para_chars)

        if chapter_changed:
            _flush_para()
            cur_ch_idx = ch_idx
            if ch_idx is not None:
                ch = norm_chapters[ch_idx]
                if out_lines:
                    out_lines.append("")
                out_lines.append(
                    f"## [{fmt_ts(ch['start_time'])} - {fmt_ts(ch['end_time'])}] {ch['title']}"
                )
        elif gap_break or speaker_change or soft_cap or hard_cap:
            _flush_para()

        if para_start is None:
            para_start = start_sec
            para_parts = [txt]
            para_len = len(txt)
        else:
            para_parts.append(txt)
            para_len += 1 + len(txt)

        prev_eff_end = eff_end_sec

    _flush_para()
    return "\n".join(out_lines) + ("\n" if out_lines else "")


def cmd_clean_vtt(args: argparse.Namespace) -> int:
    path = Path(args.vtt_path)
    if not path.is_file():
        print(f"Error: file not found: {path}", file=sys.stderr)
        return 1

    raw = path.read_text(encoding="utf-8", errors="replace")
    cues = parse_subtitle_cues(raw)

    chapters: List[Dict] = []
    info_path: Optional[Path] = None
    if not args.raw_lines:
        if args.info_json:
            cand = Path(args.info_json)
            if cand.is_file():
                info_path = cand
            else:
                print(f"Warning: --info-json file not found: {cand}", file=sys.stderr)
        else:
            info_path = _find_sibling_info_json(path)

        if info_path is not None:
            try:
                meta = json.loads(info_path.read_text(encoding="utf-8", errors="replace"))
                chapters = meta.get("chapters") or []
            except Exception as exc:
                print(f"Warning: failed to read chapters from {info_path}: {exc}", file=sys.stderr)

    if args.raw_lines:
        formatted = "\n".join(f"[{fmt_ts(int(s))}] {txt}" for s, _e, txt in cues) + ("\n" if cues else "")
        out_line_count = len(cues)
    else:
        formatted = format_transcript_paragraphs(cues, chapters=chapters)
        out_line_count = len([ln for ln in formatted.splitlines() if ln.strip()])

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(formatted, encoding="utf-8")
        mode_note = "raw lines" if args.raw_lines else f"lines from {len(cues)} cues"
        ch_note = f", {len(chapters)} chapters from {info_path.name}" if (chapters and info_path) else ""
        print(f"Wrote {out_line_count} {mode_note} ({len(formatted)} chars{ch_note}) -> {out_path}")

        if args.remove_source:
            if out_path.resolve() != path.resolve():
                try:
                    path.unlink()
                    print(f"Removed source subtitle: {path}")
                except OSError as exc:
                    print(f"Warning: could not remove source subtitle {path}: {exc}", file=sys.stderr)
            else:
                print("Note: --remove-source skipped because --out resolves to the input file.", file=sys.stderr)

        print_cap = int(args.print_if_under or 0)
        if print_cap > 0:
            if len(formatted) <= print_cap:
                print(f"\n--- TRANSCRIPT ({len(formatted)} chars <= {print_cap}) ---")
                print(formatted, end="")
            else:
                print(
                    f"Transcript ({len(formatted)} chars) exceeds --print-if-under {print_cap}; "
                    f"read from {out_path}."
                )
    else:
        print(formatted, end="")
    return 0


def run_ffprobe(ffprobe: str, input_path: Path) -> Dict:
    proc = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(input_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {proc.stderr.strip()}")
    return json.loads(proc.stdout)


def _cleanup_glob(directory: Path, pattern: str) -> None:
    for p in directory.glob(pattern):
        if p.is_file():
            try:
                p.unlink()
            except OSError:
                pass


def _split_media(
    ffmpeg: str,
    ffprobe: Optional[str],
    source_path: Path,
    out_dir: Path,
    stem: str,
    ext: str,
    max_bytes: int,
    total_duration: Optional[float],
    is_video: bool,
    status_label: str = "PREPARED_SPLIT",
    strict_cap_bytes: Optional[int] = None,
) -> Tuple[bool, int]:
    """Stream-copy split source_path into segments <= strict_cap_bytes.

    Returns (succeeded_under_cap, exit_code).
    """
    src_size = source_path.stat().st_size
    if not total_duration or total_duration <= 0:
        total_duration = 600.0

    cap_bytes = strict_cap_bytes or int(SAFE_SPLIT_CAP_MB * 1024 * 1024)
    num_parts = max(2, int(math.ceil((src_size / max_bytes) * 1.25)))
    seg_time = max(15, int(math.ceil(total_duration / num_parts)))

    parts: List[Path] = []
    for attempt in range(2):
        _cleanup_glob(out_dir, f"{stem}_part_*{ext}")
        pattern = str(out_dir / f"{stem}_part_%03d{ext}")
        cmd = [ffmpeg, "-y", "-i", str(source_path)]
        if is_video:
            cmd.extend(["-map", "0:V:0", "-map", "0:a?"])
        else:
            cmd.extend(["-vn", "-map", "0:a:0"])
        cmd.extend(
            [
                "-c",
                "copy",
                "-f",
                "segment",
                "-segment_time",
                str(seg_time),
                "-reset_timestamps",
                "1",
            ]
        )
        if ext in (".mp4", ".m4a"):
            cmd.extend(["-segment_format_options", "movflags=+faststart"])
        cmd.append(pattern)

        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode != 0:
            _cleanup_glob(out_dir, f"{stem}_part_*{ext}")
            if attempt == 0:
                # Retry without segment_format_options in case older ffmpeg dislikes it
                cmd = [p for p in cmd if p not in ("-segment_format_options", "movflags=+faststart")]
                proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
            if proc.returncode != 0:
                print(f"Warning: ffmpeg stream-copy split failed:\n{proc.stderr.strip()}", file=sys.stderr)
                _cleanup_glob(out_dir, f"{stem}_part_*{ext}")
                return False, 1

        parts = sorted(out_dir.glob(f"{stem}_part_*{ext}"))
        if not parts:
            return False, 1

        max_part_size = max(p.stat().st_size for p in parts)
        if max_part_size <= cap_bytes:
            break

        # One retry with tighter segment time if VBR spike pushed a chunk over cap
        if attempt == 0 and seg_time > 15:
            shrink = max(1.5, (max_part_size / max_bytes) * 1.25)
            new_seg_time = max(10, int(seg_time / shrink))
            if new_seg_time < seg_time:
                seg_time = new_seg_time
                continue
        # Still over cap after retry
        if strict_cap_bytes is not None:
            _cleanup_glob(out_dir, f"{stem}_part_*{ext}")
            return False, 1

    print(f"STATUS: {status_label}")
    print(f"KIND: {'VIDEO' if is_video else 'AUDIO'}")
    print(f"PARTS: {len(parts)}")
    offset_sec = 0.0
    for part in parts:
        p_size = part.stat().st_size
        p_dur: Optional[float] = None
        if ffprobe:
            try:
                p_meta = run_ffprobe(ffprobe, part)
                d = (p_meta.get("format") or {}).get("duration")
                if d:
                    p_dur = float(d)
            except Exception:
                pass
        end_sec = offset_sec + (p_dur or seg_time)
        warn = " [WARNING > 100 MB]" if p_size > HARD_LIMIT_MB * 1024 * 1024 else ""
        print(f"  - {part} | {fmt_mb(p_size)} | orig [{fmt_ts(offset_sec)} - {fmt_ts(end_sec)}]{warn}")
        offset_sec = end_sec
    return True, 0


def cmd_prepare_local(args: argparse.Namespace) -> int:
    src = Path(args.input_file).resolve()
    if not src.is_file():
        print(f"Error: file not found: {src}", file=sys.stderr)
        return 1

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    max_mb = min(float(args.max_mb), SAFE_SPLIT_CAP_MB)
    max_bytes = int(max_mb * 1024 * 1024)
    size_bytes = src.stat().st_size
    ext = src.suffix.lower()

    ffprobe, _ = find_binary("ffprobe")
    ffmpeg, _ = find_binary("ffmpeg")

    duration: Optional[float] = None
    has_video = ext not in ALL_MEDIA_AUDIO_ONLY_EXTS
    v_codec: Optional[str] = None
    v_width: int = 0
    v_height: int = 0
    is_portrait: bool = False
    a_codecs: List[str] = []

    if ffprobe:
        try:
            meta = run_ffprobe(ffprobe, src)
            dur_str = (meta.get("format") or {}).get("duration")
            if dur_str:
                duration = float(dur_str)
            streams = meta.get("streams") or []
            v_streams = [
                s
                for s in streams
                if s.get("codec_type") == "video" and (s.get("disposition") or {}).get("attached_pic") != 1
            ]
            has_video = len(v_streams) > 0
            if v_streams:
                v_codec = (v_streams[0].get("codec_name") or "").lower() or None
                v_width = int(v_streams[0].get("width") or 0)
                v_height = int(v_streams[0].get("height") or 0)
                is_portrait = v_width > 0 and v_height > v_width
            a_codecs = [
                (s.get("codec_name") or "").lower()
                for s in streams
                if s.get("codec_type") == "audio" and s.get("codec_name")
            ]
        except Exception as exc:
            print(f"Warning: ffprobe inspection failed ({exc}); falling back to extension check.", file=sys.stderr)

    supported_native = (ext in VIDEO_EXTS) or (ext in AUDIO_EXTS)
    if supported_native and size_bytes <= max_bytes:
        kind = "VIDEO" if (ext in VIDEO_EXTS and has_video) else "AUDIO"
        print("STATUS: READY")
        print(f"KIND: {kind}")
        print(f"FILE: {src}")
        print(f"SIZE: {fmt_mb(size_bytes)}")
        if v_codec or a_codecs or ffprobe:
            print(f"CODECS: video={v_codec or 'none'}, audio={','.join(a_codecs) or 'none'}")
        if kind == "VIDEO" and v_width > 0 and v_height > 0:
            orient = "portrait" if is_portrait else ("square" if v_width == v_height else "landscape")
            print(f"RESOLUTION: {v_width}x{v_height} ({orient})")
        if kind == "VIDEO" and ffprobe and not a_codecs:
            print('AUDIO_STREAM: none (silent video — pass ContentLayers=["frames"] only)')
        if duration:
            print(f"DURATION: {fmt_ts(duration)} ({int(round(duration * 1000))} ms)")
            if kind == "VIDEO":
                est_frames = max(1, int(math.ceil(duration * 0.2)))
                layers = "['frames']" if (ffprobe and not a_codecs) else "['frames','transcript']"
                print(
                    f"SUGGESTED_SKIM: FPS=0.2, MediaResolution=low, ContentLayers={layers} (~{est_frames} frames)"
                )
        return 0

    if not ffmpeg:
        print(
            f"Error: {src.name} ({fmt_mb(size_bytes)}, ext={ext}) requires ffmpeg to remux/downscale/split, but ffmpeg was not found.",
            file=sys.stderr,
        )
        return 1

    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", src.stem).strip("_") or "media"

    # Audio-only transcode/split path
    if not has_video:
        target_m4a = out_dir / f"{stem}_prep.m4a"
        proc = subprocess.run(
            [ffmpeg, "-y", "-i", str(src), "-vn", "-c:a", "aac", "-b:a", "64k", "-movflags", "+faststart", str(target_m4a)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0:
            print(f"Error: ffmpeg audio transcode failed:\n{proc.stderr}", file=sys.stderr)
            return 1
        if target_m4a.stat().st_size <= max_bytes:
            print("STATUS: PREPARED")
            print("KIND: AUDIO")
            print(f"FILE: {target_m4a}")
            print(f"SIZE: {fmt_mb(target_m4a.stat().st_size)}")
            if duration:
                print(f"DURATION: {fmt_ts(duration)} ({int(round(duration * 1000))} ms)")
            return 0
        ok, code = _split_media(
            ffmpeg, ffprobe, target_m4a, out_dir, stem, ".m4a", max_bytes, duration, is_video=False
        )
        return 0 if ok else code

    # Video Step 1 -> try lossless remux if already under size cap but non-native container
    if size_bytes <= max_bytes and ext not in VIDEO_EXTS:
        remuxed = out_dir / f"{stem}_remux.mp4"
        proc = subprocess.run(
            [
                ffmpeg,
                "-y",
                "-i",
                str(src),
                "-map",
                "0:V:0",
                "-map",
                "0:a?",
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(remuxed),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode == 0 and remuxed.is_file() and remuxed.stat().st_size <= max_bytes:
            print("STATUS: PREPARED_REMUX")
            print("KIND: VIDEO")
            print(f"FILE: {remuxed}")
            print(f"SIZE: {fmt_mb(remuxed.stat().st_size)}")
            if ffprobe and not a_codecs:
                print('AUDIO_STREAM: none (silent video — pass ContentLayers=["frames"] only)')
            if duration:
                print(f"DURATION: {fmt_ts(duration)} ({int(round(duration * 1000))} ms)")
            return 0
        if remuxed.exists():
            remuxed.unlink()

    # Video Step 2 -> instant stream-copy split for oversized MP4 with MP4-compatible codecs
    mp4_codecs_ok = (
        v_codec in MP4_COMPAT_VCODECS
        and all(c in MP4_COMPAT_ACODECS for c in a_codecs)
    )
    if size_bytes > max_bytes and ext == ".mp4" and mp4_codecs_ok and not args.reencode:
        ok, _ = _split_media(
            ffmpeg,
            ffprobe,
            src,
            out_dir,
            stem,
            ".mp4",
            max_bytes,
            duration,
            is_video=True,
            status_label="PREPARED_SPLIT_COPY",
            strict_cap_bytes=int(SAFE_SPLIT_CAP_MB * 1024 * 1024),
        )
        if ok:
            if ffprobe and not a_codecs:
                print('AUDIO_STREAM: none (silent video — pass ContentLayers=["frames"] only)')
            return 0
        print("Note: Direct stream-copy split could not keep all chunks <= 95 MB; falling back to re-encode.", file=sys.stderr)

    # Video Step 3 -> downscale/re-encode to compact H.264/AAC MP4
    target_h = int(args.height)
    vf = f"scale='min({target_h},iw)':-2" if is_portrait else f"scale=-2:'min({target_h},ih)'"
    encoded = out_dir / f"{stem}_{target_h}p.mp4"
    proc = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-i",
            str(src),
            "-map",
            "0:V:0",
            "-map",
            "0:a?",
            "-vf",
            vf,
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "veryfast",
            "-crf",
            "28",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-movflags",
            "+faststart",
            str(encoded),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        print(f"Error: ffmpeg video encode failed:\n{proc.stderr}", file=sys.stderr)
        return 1

    if encoded.stat().st_size <= max_bytes:
        print("STATUS: PREPARED_ENCODED")
        print("KIND: VIDEO")
        print(f"FILE: {encoded}")
        print(f"SIZE: {fmt_mb(encoded.stat().st_size)}")
        if ffprobe and not a_codecs:
            print('AUDIO_STREAM: none (silent video — pass ContentLayers=["frames"] only)')
        if duration:
            print(f"DURATION: {fmt_ts(duration)} ({int(round(duration * 1000))} ms)")
        return 0

    # Video Step 4 -> still over max_bytes, split encoded MP4 into <95 MB segments
    ok, code = _split_media(
        ffmpeg, ffprobe, encoded, out_dir, stem, ".mp4", max_bytes, duration, is_video=True
    )
    return 0 if ok else code


def cmd_trim(args: argparse.Namespace) -> int:
    src = Path(args.input_file).resolve()
    if not src.is_file():
        print(f"Error: file not found: {src}", file=sys.stderr)
        return 1

    try:
        start_sec = parse_time_arg(args.start) if args.start else 0.0
        end_sec = parse_time_arg(args.end) if args.end else None
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if end_sec is not None and end_sec <= start_sec:
        print("Error: --end must be greater than --start.", file=sys.stderr)
        return 1

    ffmpeg, _ = find_binary("ffmpeg")
    ffprobe, _ = find_binary("ffprobe")
    if not ffmpeg:
        print("Error: ffmpeg not found; cannot trim media.", file=sys.stderr)
        return 1

    ext = src.suffix.lower()
    has_video = ext not in ALL_MEDIA_AUDIO_ONLY_EXTS
    v_codec: Optional[str] = None
    a_codecs: List[str] = []
    total_dur: Optional[float] = None

    if ffprobe:
        try:
            meta = run_ffprobe(ffprobe, src)
            dur_str = (meta.get("format") or {}).get("duration")
            if dur_str:
                total_dur = float(dur_str)
            streams = meta.get("streams") or []
            v_streams = [
                s
                for s in streams
                if s.get("codec_type") == "video" and (s.get("disposition") or {}).get("attached_pic") != 1
            ]
            has_video = len(v_streams) > 0
            if v_streams:
                v_codec = (v_streams[0].get("codec_name") or "").lower() or None
            a_codecs = [
                (s.get("codec_name") or "").lower()
                for s in streams
                if s.get("codec_type") == "audio" and s.get("codec_name")
            ]
        except Exception as exc:
            print(f"Warning: ffprobe inspection failed ({exc}).", file=sys.stderr)

    if total_dur is not None and start_sec >= total_dur:
        print(
            f"Error: --start ({fmt_ts(start_sec)}) is beyond media duration ({fmt_ts(total_dur)}).",
            file=sys.stderr,
        )
        return 1

    clip_dur = (end_sec - start_sec) if end_sec is not None else None
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", src.stem).strip("_") or "media"
    end_slug = fmt_ts_slug(end_sec) if end_sec is not None else "end"
    out_ext = ".mp4" if has_video else ".m4a"
    out_path = out_dir / f"{stem}_trim_{fmt_ts_slug(start_sec)}_{end_slug}{out_ext}"

    def _run_trim(reencode: bool) -> subprocess.CompletedProcess:
        cmd = [ffmpeg, "-y"]
        if start_sec > 0:
            cmd.extend(["-ss", f"{start_sec:.3f}"])
        cmd.extend(["-i", str(src)])
        if clip_dur is not None:
            cmd.extend(["-t", f"{clip_dur:.3f}"])
        if has_video:
            cmd.extend(["-map", "0:V:0", "-map", "0:a?"])
            if reencode:
                cmd.extend(
                    [
                        "-c:v",
                        "libx264",
                        "-pix_fmt",
                        "yuv420p",
                        "-preset",
                        "veryfast",
                        "-crf",
                        "24",
                        "-c:a",
                        "aac",
                        "-b:a",
                        "96k",
                    ]
                )
            else:
                cmd.extend(["-c", "copy", "-avoid_negative_ts", "make_zero"])
        else:
            cmd.extend(["-vn", "-map", "0:a:0"])
            if reencode:
                cmd.extend(["-c:a", "aac", "-b:a", "64k"])
            else:
                cmd.extend(["-c", "copy", "-avoid_negative_ts", "make_zero"])
        cmd.extend(["-movflags", "+faststart", str(out_path)])
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")

    mp4_copy_ok = (
        has_video
        and v_codec in MP4_COMPAT_VCODECS
        and all(c in MP4_COMPAT_ACODECS for c in a_codecs)
    ) or (not has_video and all(c in MP4_COMPAT_ACODECS for c in a_codecs))

    status = "TRIMMED_COPY"
    if args.reencode or not mp4_copy_ok:
        proc = _run_trim(reencode=True)
        status = "TRIMMED_ENCODED"
    else:
        proc = _run_trim(reencode=False)
        if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size == 0:
            proc = _run_trim(reencode=True)
            status = "TRIMMED_ENCODED"

    if proc.returncode != 0 or not out_path.is_file():
        print(f"Error: ffmpeg trim failed:\n{proc.stderr}", file=sys.stderr)
        return 1

    out_size = out_path.stat().st_size
    out_dur: Optional[float] = clip_dur
    if ffprobe:
        try:
            o_meta = run_ffprobe(ffprobe, out_path)
            d = (o_meta.get("format") or {}).get("duration")
            if d:
                out_dur = float(d)
        except Exception:
            pass

    actual_end = start_sec + (out_dur or 0.0)
    print(f"STATUS: {status}")
    print(f"KIND: {'VIDEO' if has_video else 'AUDIO'}")
    print(f"FILE: {out_path}")
    print(f"SIZE: {fmt_mb(out_size)}")
    if has_video and ffprobe and not a_codecs:
        print('AUDIO_STREAM: none (silent video — pass ContentLayers=["frames"] only)')
    if out_dur is not None:
        print(f"DURATION: {fmt_ts(out_dur)} ({int(round(out_dur * 1000))} ms)")
    print(
        f"ORIG_RANGE: [{fmt_ts(start_sec)} - {fmt_ts(actual_end)}] "
        f"(add +{int(round(start_sec))}s to clip timestamps for original video time)"
    )
    if out_size > SAFE_SPLIT_CAP_MB * 1024 * 1024:
        print("WARNING: Trimmed clip still exceeds 95 MB; narrow the range or pass --reencode / prepare-local.")
    return 0


def _find_monospace_font() -> Optional[str]:
    candidates = [
        r"C:\Windows\Fonts\consola.ttf",
        r"C:\Windows\Fonts\arial.ttf",
        r"C:\Windows\Fonts\segoeui.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/System/Library/Fonts/Menlo.ttc",
        "/System/Library/Fonts/Helvetica.ttc",
    ]
    for cand in candidates:
        if os.path.isfile(cand):
            return cand
    return None


def _escape_ffmpeg_filter_path(path_str: str) -> str:
    # Normalize slashes and escape colon/quotes for ffmpeg filtergraph strings
    return path_str.replace("\\", "/").replace(":", r"\:").replace("'", r"\'")


def _escape_drawtext(text: str) -> str:
    return text.replace("\\", "\\\\").replace(":", r"\:").replace("'", r"\'")


def _build_tiled_image(
    ffmpeg: str,
    labeled_items: List[Tuple[str, Path]],
    out_path: Path,
    cols: int,
    tile_w: int,
    tile_h: int,
    fontsize: int = 18,
) -> Tuple[bool, Tuple[int, int], bool]:
    """Generate a tiled PNG image with optional drawtext labels per tile.

    Returns (ok, (cols, rows), has_labels).
    """
    n = len(labeled_items)
    if n == 0:
        return False, (0, 0), False

    actual_cols = max(1, min(cols, n))
    rows = int(math.ceil(n / actual_cols))
    font_path = _find_monospace_font()

    def _run_sheet(with_labels: bool) -> bool:
        filter_lines: List[str] = []
        v_labels: List[str] = []
        for idx, (label_text, _fpath) in enumerate(labeled_items):
            base_chain = (
                f"[{idx}:v]scale={tile_w}:{tile_h}:force_original_aspect_ratio=decrease,"
                f"pad={tile_w}:{tile_h}:(ow-iw)/2:(oh-ih)/2:black"
            )
            if with_labels and font_path and label_text:
                label = _escape_drawtext(label_text)
                f_esc = _escape_ffmpeg_filter_path(font_path)
                base_chain += (
                    f",drawtext=fontfile='{f_esc}':text='{label}':fontcolor=white:"
                    f"fontsize={fontsize}:box=1:boxcolor=black@0.75:boxborderw=5:x=8:y=8"
                )
            filter_lines.append(f"{base_chain}[v{idx}]")
            v_labels.append(f"[v{idx}]")

        if n == 1:
            tail = "[v0]tile=1x1:padding=8:margin=8:color=black[outv]"
        else:
            tail = "".join(v_labels) + f"concat=n={n}:v=1:a=0,tile={actual_cols}x{rows}:padding=8:margin=8:color=black[outv]"
        filter_lines.append(tail)
        script_text = ";\n".join(filter_lines) + "\n"

        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".ffscript", dir=str(out_path.parent), encoding="utf-8", delete=False
        ) as tf:
            tf.write(script_text)
            script_file = tf.name

        try:
            for fc_opt in ("-/filter_complex", "-filter_complex_script"):
                cmd = [ffmpeg, "-y"]
                for _lbl, fpath in labeled_items:
                    cmd.extend(["-i", str(fpath)])
                cmd.extend(
                    [
                        fc_opt,
                        script_file,
                        "-map",
                        "[outv]",
                        "-frames:v",
                        "1",
                        "-update",
                        "1",
                        str(out_path),
                    ]
                )
                proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
                if proc.returncode == 0 and out_path.is_file():
                    return True
                if "Unrecognized option" not in (proc.stderr or ""):
                    break
            return False
        finally:
            try:
                os.unlink(script_file)
            except OSError:
                pass

    if font_path and _run_sheet(with_labels=True):
        return True, (actual_cols, rows), True
    if _run_sheet(with_labels=False):
        return True, (actual_cols, rows), False
    return False, (actual_cols, rows), False


def _build_contact_sheet(
    ffmpeg: str,
    frames: List[Tuple[float, Path]],
    out_path: Path,
    cols: int,
    is_portrait: bool,
) -> Tuple[bool, Tuple[int, int], bool]:
    """Generate a tiled contact sheet PNG.

    Returns (ok, (cols, rows), has_labels).
    """
    tile_w, tile_h = (270, 480) if is_portrait else (480, 270)
    labeled = [(f"#{idx + 1} {fmt_ts(ts_sec)}", fpath) for idx, (ts_sec, fpath) in enumerate(frames)]
    return _build_tiled_image(ffmpeg, labeled, out_path, cols=cols, tile_w=tile_w, tile_h=tile_h, fontsize=18)


def _compute_storyboard_ranges(
    fragments: List[Dict],
    total_duration: Optional[float] = None,
) -> List[Dict]:
    """Compute cumulative [start_sec, end_sec] ranges for storyboard fragments."""
    valid = [fr for fr in (fragments or []) if isinstance(fr, dict) and fr.get("url")]
    if not valid:
        return []
    fallback_dur = (
        float(total_duration) / len(valid)
        if (isinstance(total_duration, (int, float)) and total_duration > 0)
        else 10.0
    )
    out: List[Dict] = []
    cursor = 0.0
    for idx, fr in enumerate(valid):
        raw_dur = fr.get("duration")
        dur = float(raw_dur) if isinstance(raw_dur, (int, float)) and raw_dur > 0 else fallback_dur
        start = cursor
        end = cursor + dur
        if isinstance(total_duration, (int, float)) and total_duration > 0 and idx == len(valid) - 1:
            if start < total_duration and end > total_duration:
                end = float(total_duration)
        out.append({"index": idx, "url": str(fr["url"]), "start_sec": start, "end_sec": end})
        cursor = end
    return out


def select_storyboard_sheets(
    fragments: List[Dict],
    chapters: Optional[List[Dict]] = None,
    max_sheets: int = 8,
    total_duration: Optional[float] = None,
) -> List[Dict]:
    """Select up to max_sheets storyboard fragments (chapter-aligned or evenly spaced, chronological)."""
    sheets = _compute_storyboard_ranges(fragments, total_duration=total_duration)
    if not sheets:
        return []

    cap = max(1, int(max_sheets))
    if len(sheets) <= cap:
        return sheets

    norm_chapters = _normalize_chapters(chapters)
    if norm_chapters:
        total_end = sheets[-1]["end_sec"]
        for ch in norm_chapters:
            if ch["end_time"] is None:
                ch["end_time"] = total_end

        if len(norm_chapters) > cap:
            if cap == 1:
                chosen_chapters = [norm_chapters[0]]
            else:
                ch_indices = [
                    int(round(i * (len(norm_chapters) - 1) / (cap - 1))) for i in range(cap)
                ]
                seen_ch = set()
                chosen_chapters = []
                for ci in ch_indices:
                    if ci not in seen_ch:
                        seen_ch.add(ci)
                        chosen_chapters.append(norm_chapters[ci])
        else:
            chosen_chapters = norm_chapters

        picked_indices: List[int] = []
        seen_idx = set()
        for ch in chosen_chapters:
            mid = 0.5 * (ch["start_time"] + (ch["end_time"] if ch["end_time"] is not None else ch["start_time"]))
            match_i: Optional[int] = None
            for i, sh in enumerate(sheets):
                if sh["start_sec"] <= mid <= sh["end_sec"]:
                    match_i = i
                    break
            if match_i is None:
                match_i = min(
                    range(len(sheets)),
                    key=lambda i: abs(0.5 * (sheets[i]["start_sec"] + sheets[i]["end_sec"]) - mid),
                )
            if match_i not in seen_idx:
                seen_idx.add(match_i)
                picked_indices.append(match_i)

        if picked_indices:
            picked_indices.sort()
            return [sheets[i] for i in picked_indices[:cap]]

    # Evenly spaced across all sheets (preserving first & last)
    if cap == 1:
        return [sheets[0]]
    indices = [int(round(i * (len(sheets) - 1) / (cap - 1))) for i in range(cap)]
    seen = set()
    selected: List[Dict] = []
    for ix in indices:
        if ix not in seen:
            seen.add(ix)
            selected.append(sheets[ix])
    return selected


def _probe_image_tile_size(
    ffprobe: Optional[str],
    sample_path: Path,
    max_long_edge: int = 960,
) -> Tuple[int, int]:
    """Choose crisp even tile dimensions for storyboard sheets based on the first sheet."""
    if ffprobe:
        try:
            meta = run_ffprobe(ffprobe, sample_path)
            for s in meta.get("streams") or []:
                if s.get("codec_type") == "video":
                    w = int(s.get("width") or 0)
                    h = int(s.get("height") or 0)
                    if w > 0 and h > 0:
                        long_edge = max(w, h)
                        if long_edge > max_long_edge:
                            scale = max_long_edge / float(long_edge)
                            w = int(round(w * scale))
                            h = int(round(h * scale))
                        w = max(2, w - (w % 2))
                        h = max(2, h - (h % 2))
                        return w, h
        except Exception:
            pass
    return 800, 450


def stitch_storyboard_sheets(
    ffmpeg: str,
    sheet_items: List[Tuple[Dict, Path]],
    out_path: Path,
    cols: int = 2,
    ffprobe: Optional[str] = None,
) -> Tuple[bool, Tuple[int, int], bool]:
    """Stitch downloaded storyboard JPEG sheets into a single timestamp-labeled PNG."""
    if not sheet_items:
        return False, (0, 0), False
    tile_w, tile_h = _probe_image_tile_size(ffprobe, sheet_items[0][1])
    labeled: List[Tuple[str, Path]] = []
    for idx, (meta, fpath) in enumerate(sheet_items, start=1):
        lbl = f"#{idx} [{fmt_ts(meta['start_sec'])} - {fmt_ts(meta['end_sec'])}]"
        labeled.append((lbl, fpath))
    fontsize = max(14, min(24, int(round(tile_h * 0.045))))
    return _build_tiled_image(
        ffmpeg, labeled, out_path, cols=max(1, int(cols)), tile_w=tile_w, tile_h=tile_h, fontsize=fontsize
    )


def cmd_storyboard(args: argparse.Namespace) -> int:
    path = Path(args.json_path).resolve()
    if not path.is_file():
        print(f"Error: file not found: {path}", file=sys.stderr)
        return 1

    data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    sb_fmt = _pick_best_storyboard_format(data)
    if not sb_fmt:
        print(
            f"Error: no storyboard formats with fragments found in {path.name}. "
            "Proceed to Tier 1.5 keyframes or Tier 2 video.",
            file=sys.stderr,
        )
        return 1

    ffmpeg, _ = find_binary("ffmpeg")
    ffprobe, _ = find_binary("ffprobe")
    if not ffmpeg:
        print("Error: ffmpeg not found; cannot stitch storyboard overview.", file=sys.stderr)
        return 1

    all_frags = sb_fmt.get("fragments") or []
    total_available = len([fr for fr in all_frags if isinstance(fr, dict) and fr.get("url")])
    selected = select_storyboard_sheets(
        all_frags,
        chapters=data.get("chapters"),
        max_sheets=args.max_sheets,
        total_duration=data.get("duration"),
    )
    if not selected:
        print(f"Error: storyboard format had no usable fragment URLs in {path.name}.", file=sys.stderr)
        return 1

    extractor_key = (data.get("extractor_key") or "").strip()
    vid_id = (data.get("id") or "").strip()
    file_stem = path.name[:-len(".info.json")] if path.name.endswith(".info.json") else path.stem
    cache_key = f"{extractor_key}_{vid_id}" if (extractor_key and vid_id) else (vid_id or file_stem)

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{cache_key}_storyboard.png"

    headers: Dict[str, str] = {}
    for k, v in (sb_fmt.get("http_headers") or {}).items():
        if isinstance(k, str) and isinstance(v, str):
            headers[k] = v
    if not any(k.lower() == "user-agent" for k in headers):
        headers["User-Agent"] = "Mozilla/5.0"

    tmp_dir = Path(tempfile.mkdtemp(prefix=f".storyboard_{cache_key}_", dir=str(out_dir)))
    try:
        downloaded: List[Tuple[Dict, Path]] = []
        last_err: Optional[str] = None
        for idx, meta in enumerate(selected, start=1):
            dest = tmp_dir / f"sheet_{idx:03d}.jpg"
            try:
                req = urllib.request.Request(meta["url"], headers=headers)
                with urllib.request.urlopen(req, timeout=20) as resp:
                    payload = resp.read()
                if not payload:
                    last_err = f"empty response for sheet #{meta['index'] + 1}"
                    continue
                dest.write_bytes(payload)
                downloaded.append((meta, dest))
            except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as exc:
                last_err = str(exc)
                print(
                    f"Warning: failed to download storyboard sheet #{meta['index'] + 1}: {exc}",
                    file=sys.stderr,
                )

        if not downloaded:
            print(
                f"Error: failed to download any storyboard sheets ({last_err or 'unknown error'}). "
                "Ensure network access (BypassSandbox: true) or refresh .info.json via Step 0A if URLs expired.",
                file=sys.stderr,
            )
            return 1

        ok, (c, r), labeled = stitch_storyboard_sheets(
            ffmpeg, downloaded, out_path, cols=args.cols, ffprobe=ffprobe
        )
        if not ok or not out_path.is_file():
            print("Error: ffmpeg failed to stitch storyboard sheets into PNG.", file=sys.stderr)
            return 1

        sb_id = sb_fmt.get("format_id") or "sb"
        label_note = "labeled" if labeled else "unlabeled fallback"
        print("STATUS: STORYBOARD_READY")
        print(f"FILE: {out_path}")
        print(f"SIZE: {fmt_kb_or_mb(out_path.stat().st_size)}")
        print(f"GRID: {c}x{r} ({label_note})")
        print(f"SHEETS: {len(downloaded)} / {total_available} ({sb_id})")
        print("INDEX:")
        for idx, (meta, _fpath) in enumerate(downloaded, start=1):
            print(
                f"  {idx:02d} | [{fmt_ts(meta['start_sec'])} - {fmt_ts(meta['end_sec'])}] | "
                f"sheet #{meta['index'] + 1}"
            )
        return 0
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


PTS_TIME_RE = re.compile(r"pts_time:\s*([0-9]+(?:\.[0-9]+)?)")


def cmd_extract_scenes(args: argparse.Namespace) -> int:
    src = Path(args.input_file).resolve()
    if not src.is_file():
        print(f"Error: file not found: {src}", file=sys.stderr)
        return 1

    threshold = float(args.threshold)
    if not (0.0 < threshold < 1.0):
        print("Error: --threshold must be between 0.0 and 1.0 (e.g. 0.25).", file=sys.stderr)
        return 1

    max_frames = max(1, int(args.max_frames))
    min_interval = max(0.0, float(args.min_interval))
    max_width = max(0, int(args.width))
    sample_fps = float(args.sample_fps)
    if sample_fps < 0:
        print("Error: --sample-fps must be >= 0 (e.g. 2.0, or 0 to disable pre-filtering).", file=sys.stderr)
        return 1
    cols = max(1, int(args.cols))
    include_first = not bool(args.no_include_first)

    try:
        start_sec = parse_time_arg(args.start) if args.start else 0.0
        end_sec = parse_time_arg(args.end) if args.end else None
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if end_sec is not None and end_sec <= start_sec:
        print("Error: --end must be greater than --start.", file=sys.stderr)
        return 1
    clip_dur = (end_sec - start_sec) if end_sec is not None else None

    ffmpeg, _ = find_binary("ffmpeg")
    ffprobe, _ = find_binary("ffprobe")
    if not ffmpeg:
        print("Error: ffmpeg not found; cannot extract scene keyframes.", file=sys.stderr)
        return 1

    is_portrait = False
    if ffprobe:
        try:
            meta = run_ffprobe(ffprobe, src)
            v_streams = [
                s
                for s in (meta.get("streams") or [])
                if s.get("codec_type") == "video" and (s.get("disposition") or {}).get("attached_pic") != 1
            ]
            if v_streams:
                w = int(v_streams[0].get("width") or 0)
                h = int(v_streams[0].get("height") or 0)
                if w > 0 and h > w:
                    is_portrait = True
        except Exception:
            pass

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", src.stem).strip("_") or "video"

    # Clean stale scene outputs for this specific stem
    _cleanup_glob(out_dir, f"{stem}_scene_*.png")
    sheet_path = out_dir / f"{stem}_contact_sheet.png"
    if args.contact_sheet and sheet_path.exists():
        try:
            sheet_path.unlink()
        except OSError:
            pass

    tmp_dir = Path(tempfile.mkdtemp(prefix=f".scenes_{stem}_", dir=str(out_dir)))
    try:
        select_expr = f"eq(n,0)+gt(scene,{threshold})" if include_first else f"gt(scene,{threshold})"
        vf_parts: List[str] = []
        if sample_fps > 0:
            vf_parts.append(f"fps={sample_fps:g}")
        vf_parts.append(f"select='{select_expr}'")
        if max_width > 0:
            vf_parts.append(f"scale='min({max_width},iw)':-2")
        vf_parts.append("showinfo")
        vf = ",".join(vf_parts)

        raw_pattern = str(tmp_dir / "raw_%05d.png")
        ff_cmd = [ffmpeg, "-y"]
        if start_sec > 0:
            ff_cmd.extend(["-ss", f"{start_sec:.3f}"])
        ff_cmd.extend(["-i", str(src)])
        if clip_dur is not None:
            ff_cmd.extend(["-t", f"{clip_dur:.3f}"])
        ff_cmd.extend(["-vf", vf, "-fps_mode", "vfr", raw_pattern])
        proc = subprocess.run(
            ff_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if proc.returncode != 0:
            print(f"Error: ffmpeg scene extraction failed:\n{proc.stderr}", file=sys.stderr)
            return 1

        raw_files = sorted(tmp_dir.glob("raw_*.png"))
        timestamps: List[float] = []
        for line in proc.stderr.splitlines():
            if "showinfo" in line and "pts_time:" in line:
                m = PTS_TIME_RE.search(line)
                if m:
                    timestamps.append(start_sec + float(m.group(1)))

        if not raw_files:
            print("STATUS: NO_SCENES_FOUND")
            print(f"SOURCE: {src}")
            print(f"THRESHOLD: {threshold}")
            print("HINT: Try lowering --threshold (e.g. 0.10 or 0.15) or omit --no-include-first.")
            return 0

        # Pair raw frames with parsed timestamps
        paired: List[Tuple[float, Path]] = []
        for idx, rf in enumerate(raw_files):
            ts = timestamps[idx] if idx < len(timestamps) else float(idx)
            paired.append((ts, rf))

        raw_count = len(paired)

        # Enforce min_interval to suppress burst detections across animated transitions
        filtered: List[Tuple[float, Path]] = []
        for ts, rf in paired:
            if not filtered or (ts - filtered[-1][0]) >= min_interval:
                filtered.append((ts, rf))

        # Enforce max_frames cap with uniform timeline sampling (preserving first & last)
        if len(filtered) > max_frames:
            if max_frames == 1:
                selected = [filtered[0]]
            else:
                n_f = len(filtered)
                indices = [int(round(i * (n_f - 1) / (max_frames - 1))) for i in range(max_frames)]
                seen_idx = set()
                selected = []
                for ix in indices:
                    if ix not in seen_idx:
                        seen_idx.add(ix)
                        selected.append(filtered[ix])
        else:
            selected = filtered

        final_frames: List[Tuple[float, Path]] = []
        for idx, (ts, rf) in enumerate(selected, start=1):
            dest = out_dir / f"{stem}_scene_{idx:03d}_{fmt_ts_slug(ts)}.png"
            shutil.move(str(rf), str(dest))
            final_frames.append((ts, dest))

        print("STATUS: SCENES_EXTRACTED")
        print(f"SOURCE: {src}")
        if start_sec > 0 or end_sec is not None:
            end_label = fmt_ts(end_sec) if end_sec is not None else "end"
            print(f"WINDOW: [{fmt_ts(start_sec)} - {end_label}] (timestamps below are original video time)")
        print(f"THRESHOLD: {threshold}")
        print(f"SAMPLE_FPS: {f'{sample_fps:g}' if sample_fps > 0 else 'off (all frames)'}")
        print(f"RAW_DETECTIONS: {raw_count}")
        print(f"KEPT_FRAMES: {len(final_frames)} (min_interval={min_interval}s, max_frames={max_frames})")
        print("FRAMES:")
        for idx, (ts, fpath) in enumerate(final_frames, start=1):
            print(f"  {idx:03d} | [{fmt_ts(ts)}] | {fpath} | {fmt_kb_or_mb(fpath.stat().st_size)}")

        if args.contact_sheet:
            ok, (c, r), labeled = _build_contact_sheet(ffmpeg, final_frames, sheet_path, cols, is_portrait)
            if ok:
                label_note = "labeled" if labeled else "unlabeled fallback"
                print(
                    f"CONTACT_SHEET: {sheet_path} ({c}x{r} grid, {label_note}, {fmt_kb_or_mb(sheet_path.stat().st_size)})"
                )
            else:
                print("Warning: failed to generate contact sheet.", file=sys.stderr)

        if len(final_frames) <= 1:
            print(
                f"HINT: Only {len(final_frames)} frame captured at threshold={threshold}. "
                "For subtle slides or whiteboards, retry with --threshold 0.10 or 0.15."
            )
        return 0
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def resolve_sample_timestamps(
    timestamps_raw: Optional[str] = None,
    interval: Optional[float] = None,
    start_raw: Optional[str] = None,
    end_raw: Optional[str] = None,
    duration: Optional[float] = None,
    max_frames: int = 24,
) -> Tuple[List[float], List[float], int]:
    """Resolve, validate, and cap sample timestamps.

    Returns (selected_timestamps, skipped_out_of_range, raw_valid_count).
    Raises ValueError on invalid arguments.
    """
    cap = max(1, int(max_frames))
    skipped: List[float] = []
    candidates: List[float] = []

    if timestamps_raw is not None:
        tokens = [tok.strip() for tok in timestamps_raw.split(",") if tok.strip()]
        if not tokens:
            raise ValueError("--timestamps must contain at least one timestamp (e.g. '2,6,02:16').")
        parsed: List[float] = []
        for tok in tokens:
            ts = parse_time_arg(tok)
            if ts < 0:
                raise ValueError(f"Negative timestamp not allowed: {tok!r}")
            parsed.append(ts)
        # Deduplicate while sorting chronologically
        seen_ts = set()
        for ts in sorted(parsed):
            key = round(ts, 3)
            if key not in seen_ts:
                seen_ts.add(key)
                if duration is not None and duration > 0 and ts >= duration:
                    skipped.append(ts)
                else:
                    candidates.append(ts)
    elif interval is not None:
        step = float(interval)
        if step <= 0:
            raise ValueError("--interval must be greater than 0 seconds.")
        start_sec = parse_time_arg(start_raw) if start_raw else 0.0
        end_sec = parse_time_arg(end_raw) if end_raw else None

        if duration is not None and duration > 0 and start_sec >= duration:
            raise ValueError(
                f"--start ({fmt_ts(start_sec)}) is at or beyond media duration ({fmt_ts(duration)})."
            )

        if end_sec is None:
            if duration is None or duration <= 0:
                raise ValueError(
                    "Could not determine media duration via ffprobe; pass --end <TIMESTAMP> with --interval."
                )
            effective_end = float(duration)
            strict_eof = True
        else:
            if end_sec <= start_sec:
                raise ValueError("--end must be greater than --start.")
            if duration is not None and duration > 0 and end_sec >= duration:
                effective_end = float(duration)
                strict_eof = True
            else:
                effective_end = float(end_sec)
                strict_eof = False

        k = 0
        # Limit loop safely before subsampling
        while True:
            t = start_sec + k * step
            if strict_eof:
                if t >= effective_end - 0.05:
                    break
            else:
                if t > effective_end + 1e-6:
                    break
            candidates.append(round(t, 3))
            k += 1
            if k > 100000:
                break
        if not candidates and start_sec < effective_end:
            candidates.append(round(start_sec, 3))
    else:
        raise ValueError("Provide either --timestamps or --interval.")

    raw_valid_count = len(candidates)
    if raw_valid_count > cap:
        if cap == 1:
            selected = [candidates[0]]
        else:
            indices = [int(round(i * (raw_valid_count - 1) / (cap - 1))) for i in range(cap)]
            seen_ix = set()
            selected = []
            for ix in indices:
                if ix not in seen_ix:
                    seen_ix.add(ix)
                    selected.append(candidates[ix])
    else:
        selected = candidates

    return selected, skipped, raw_valid_count


def cmd_sample_frames(args: argparse.Namespace) -> int:
    src = Path(args.input_file).resolve()
    if not src.is_file():
        print(f"Error: file not found: {src}", file=sys.stderr)
        return 1

    max_frames = max(1, int(args.max_frames))
    max_width = max(0, int(args.width))
    cols = max(1, int(args.cols))

    ffmpeg, _ = find_binary("ffmpeg")
    ffprobe, _ = find_binary("ffprobe")
    if not ffmpeg:
        print("Error: ffmpeg not found; cannot sample frames.", file=sys.stderr)
        return 1

    duration: Optional[float] = None
    is_portrait = False
    if ffprobe:
        try:
            meta = run_ffprobe(ffprobe, src)
            dur_str = (meta.get("format") or {}).get("duration")
            if dur_str:
                duration = float(dur_str)
            v_streams = [
                s
                for s in (meta.get("streams") or [])
                if s.get("codec_type") == "video" and (s.get("disposition") or {}).get("attached_pic") != 1
            ]
            if v_streams:
                w = int(v_streams[0].get("width") or 0)
                h = int(v_streams[0].get("height") or 0)
                if w > 0 and h > w:
                    is_portrait = True
        except Exception as exc:
            print(f"Warning: ffprobe inspection failed ({exc}).", file=sys.stderr)

    if args.timestamps is not None and (args.start is not None or args.end is not None):
        print("Note: --start/--end apply only to --interval mode and are ignored with --timestamps.", file=sys.stderr)

    try:
        selected_ts, skipped_ts, raw_valid_count = resolve_sample_timestamps(
            timestamps_raw=args.timestamps,
            interval=args.interval,
            start_raw=args.start,
            end_raw=args.end,
            duration=duration,
            max_frames=max_frames,
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if skipped_ts:
        skipped_str = ", ".join(fmt_ts(t) for t in skipped_ts[:10])
        more = f" (+{len(skipped_ts) - 10} more)" if len(skipped_ts) > 10 else ""
        print(
            f"Note: skipped {len(skipped_ts)} out-of-range timestamp(s) >= duration {fmt_ts(duration)}: "
            f"{skipped_str}{more}",
            file=sys.stderr,
        )

    if not selected_ts:
        dur_label = fmt_ts(duration) if duration is not None else "unknown"
        print(
            f"Error: no valid timestamps remain within media duration ({dur_label}).",
            file=sys.stderr,
        )
        return 1

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", src.stem).strip("_") or "video"

    # Clean stale sample outputs for this stem
    _cleanup_glob(out_dir, f"{stem}_sample_[0-9]*_*.png")
    sheet_path = out_dir / f"{stem}_sample_contact_sheet.png"
    if args.contact_sheet and sheet_path.exists():
        try:
            sheet_path.unlink()
        except OSError:
            pass

    tmp_dir = Path(tempfile.mkdtemp(prefix=f".samples_{stem}_", dir=str(out_dir)))
    try:
        def _extract_one(idx_ts: Tuple[int, float]) -> Tuple[int, float, Optional[Path], str]:
            idx, ts_sec = idx_ts
            tmp_png = tmp_dir / f"raw_{idx:04d}.png"
            cmd = [ffmpeg, "-y", "-ss", f"{ts_sec:.3f}", "-i", str(src), "-frames:v", "1"]
            if max_width > 0:
                cmd.extend(["-vf", f"scale='min({max_width},iw)':-2"])
            cmd.extend(["-update", "1", str(tmp_png)])
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            if proc.returncode == 0 and tmp_png.is_file() and tmp_png.stat().st_size > 0:
                return idx, ts_sec, tmp_png, ""
            err_tail = (proc.stderr or "").strip().splitlines()[-1:] or [f"exit {proc.returncode}"]
            return idx, ts_sec, None, err_tail[0]

        results: List[Tuple[int, float, Optional[Path], str]] = []
        workers = max(1, min(4, len(selected_ts)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_extract_one, list(enumerate(selected_ts, start=1))))

        results.sort(key=lambda item: item[0])
        final_frames: List[Tuple[float, Path]] = []
        for _orig_idx, ts_sec, tmp_png, err_msg in results:
            if tmp_png is None:
                print(f"Warning: could not extract frame at [{fmt_ts(ts_sec)}] ({err_msg}); skipping.", file=sys.stderr)
                continue
            out_idx = len(final_frames) + 1
            dest = out_dir / f"{stem}_sample_{out_idx:03d}_{fmt_ts_slug(ts_sec)}.png"
            shutil.move(str(tmp_png), str(dest))
            final_frames.append((ts_sec, dest))

        if not final_frames:
            print("Error: ffmpeg failed to extract any frames at the requested timestamps.", file=sys.stderr)
            return 1

        print("STATUS: FRAMES_SAMPLED")
        print(f"SOURCE: {src}")
        if args.timestamps is not None:
            print(f"MODE: timestamps (valid={raw_valid_count}, skipped_out_of_range={len(skipped_ts)})")
        else:
            win_start = fmt_ts(parse_time_arg(args.start) if args.start else 0.0)
            win_end = fmt_ts(parse_time_arg(args.end)) if args.end else (fmt_ts(duration) if duration else "end")
            print(f"MODE: interval={float(args.interval):g}s, window=[{win_start} - {win_end}]")
        print(f"KEPT_FRAMES: {len(final_frames)} (max_frames={max_frames})")
        print("FRAMES:")
        for idx, (ts_sec, fpath) in enumerate(final_frames, start=1):
            print(f"  {idx:03d} | [{fmt_ts(ts_sec)}] | {fpath} | {fmt_kb_or_mb(fpath.stat().st_size)}")

        if args.contact_sheet:
            ok, (c, r), labeled = _build_contact_sheet(ffmpeg, final_frames, sheet_path, cols, is_portrait)
            if ok:
                label_note = "labeled" if labeled else "unlabeled fallback"
                print(
                    f"CONTACT_SHEET: {sheet_path} ({c}x{r} grid, {label_note}, {fmt_kb_or_mb(sheet_path.stat().st_size)})"
                )
            else:
                print("Warning: failed to generate sample contact sheet.", file=sys.stderr)
        return 0
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Video understanding helper script")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_chk = sub.add_parser("check", help="Check yt-dlp, ffmpeg, ffprobe, and JS runtime")
    p_chk.add_argument(
        "--fast",
        action="store_true",
        help="Check binary presence and off-PATH flags only (skip --version subprocesses)",
    )

    p_ins = sub.add_parser(
        "inspect-json",
        help="Summarize yt-dlp .info.json, pick single best subtitle track, and print tiered yt-dlp commands",
    )
    p_ins.add_argument("json_path", help="Path to .info.json")
    p_ins.add_argument("--lang", help="Optional preferred subtitle language override (e.g. en, zh-Hans, ja)")

    p_vtt = sub.add_parser("clean-vtt", help="Clean and deduplicate .vtt/.srt subtitles")
    p_vtt.add_argument("vtt_path", help="Path to .vtt or .srt file")
    p_vtt.add_argument("--out", help="Optional output .txt path")
    p_vtt.add_argument("--info-json", help="Optional .info.json path for chapter headers (auto-detected if omitted)")
    p_vtt.add_argument("--raw-lines", action="store_true", help="Output raw [MM:SS] cue lines instead of grouped paragraphs")
    p_vtt.add_argument(
        "--print-if-under",
        type=int,
        default=0,
        help="When --out is set, also print transcript to stdout if length <= CHARS (default 0 = off)",
    )
    p_vtt.add_argument(
        "--remove-source",
        action="store_true",
        help="Delete the input .vtt/.srt file after writing --out successfully",
    )

    p_sb = sub.add_parser("storyboard", help="Download and stitch YouTube storyboard JPEG sheets (Tier 0.5)")
    p_sb.add_argument("json_path", help="Path to .info.json")
    p_sb.add_argument("--out-dir", required=True, help="Output scratch directory for <KEY>_storyboard.png")
    p_sb.add_argument("--max-sheets", type=int, default=8, help="Maximum storyboard sheets to include (default 8)")
    p_sb.add_argument("--cols", type=int, default=2, help="Columns in stitched storyboard PNG grid (default 2)")

    p_loc = sub.add_parser("prepare-local", help="Prepare local media for read_file")
    p_loc.add_argument("input_file", help="Path to local video/audio file")
    p_loc.add_argument("--out-dir", required=True, help="Output scratch directory")
    p_loc.add_argument("--max-mb", type=float, default=DEFAULT_MAX_MB, help="Max MB per output file (default 90, max 95)")
    p_loc.add_argument("--height", type=int, default=480, help="Target max height when re-encoding oversized video (default 480)")
    p_loc.add_argument("--reencode", action="store_true", help="Force downscale/re-encode instead of instant stream-copy split")

    p_tr = sub.add_parser("trim", help="Stream-copy trim a targeted [start, end] clip from a large local media file")
    p_tr.add_argument("input_file", help="Path to local video/audio file")
    p_tr.add_argument("--start", default="0", help="Start timestamp (seconds, MM:SS, HH:MM:SS, or 1m30s)")
    p_tr.add_argument("--end", help="End timestamp (seconds, MM:SS, HH:MM:SS, or 2m15s)")
    p_tr.add_argument("--out-dir", required=True, help="Output scratch directory")
    p_tr.add_argument("--reencode", action="store_true", help="Re-encode for frame-accurate cuts instead of stream-copy")

    p_sc = sub.add_parser("extract-scenes", help="Extract timestamped scene-change PNG keyframes (Tier 1.5)")
    p_sc.add_argument("input_file", help="Path to local or downloaded video file")
    p_sc.add_argument("--out-dir", required=True, help="Output scratch directory for PNG frames")
    p_sc.add_argument("--start", help="Optional start timestamp to scope extraction (preserves original timestamps)")
    p_sc.add_argument("--end", help="Optional end timestamp to scope extraction")
    p_sc.add_argument("--threshold", type=float, default=0.25, help="FFmpeg scene change score threshold (0.0-1.0, default 0.25)")
    p_sc.add_argument("--max-frames", type=int, default=30, help="Maximum PNG frames to keep (default 30)")
    p_sc.add_argument("--min-interval", type=float, default=1.0, help="Minimum seconds between kept frames (default 1.0)")
    p_sc.add_argument("--width", type=int, default=1280, help="Max width in px for extracted PNGs (0 = keep original, default 1280)")
    p_sc.add_argument(
        "--sample-fps",
        type=float,
        default=2.0,
        help="Pre-filter video to this FPS before scene detection (default 2.0; 0 disables pre-filtering)",
    )
    p_sc.add_argument("--no-include-first", action="store_true", help="Do not force-capture the opening frame (n=0)")
    p_sc.add_argument("--contact-sheet", action="store_true", help="Also generate a timestamp-labeled grid contact sheet PNG")
    p_sc.add_argument("--cols", type=int, default=3, help="Columns in the contact sheet grid (default 3)")

    p_sf = sub.add_parser(
        "sample-frames",
        help="Extract PNG frames at explicit timestamps or fixed intervals (Tier 1.5)",
    )
    p_sf.add_argument("input_file", help="Path to local or downloaded video file")
    p_sf.add_argument("--out-dir", required=True, help="Output scratch directory for PNG frames")
    sf_mode = p_sf.add_mutually_exclusive_group(required=True)
    sf_mode.add_argument(
        "--timestamps",
        help="Comma-separated timestamps to sample (e.g. '2,6,02:16,04:04')",
    )
    sf_mode.add_argument(
        "--interval",
        type=float,
        help="Uniform sampling interval in seconds (optionally bounded by --start/--end)",
    )
    p_sf.add_argument("--start", help="Optional start timestamp for --interval mode")
    p_sf.add_argument("--end", help="Optional end timestamp for --interval mode")
    p_sf.add_argument("--max-frames", type=int, default=24, help="Maximum PNG frames to keep (default 24)")
    p_sf.add_argument("--width", type=int, default=1280, help="Max width in px for extracted PNGs (0 = keep original, default 1280)")
    p_sf.add_argument("--contact-sheet", action="store_true", help="Also generate a timestamp-labeled grid contact sheet PNG")
    p_sf.add_argument("--cols", type=int, default=3, help="Columns in the contact sheet grid (default 3)")
    return p


def main() -> int:
    args = build_parser().parse_args()
    if args.cmd == "check":
        return cmd_check(args)
    if args.cmd == "inspect-json":
        return cmd_inspect_json(args)
    if args.cmd == "clean-vtt":
        return cmd_clean_vtt(args)
    if args.cmd == "storyboard":
        return cmd_storyboard(args)
    if args.cmd == "prepare-local":
        return cmd_prepare_local(args)
    if args.cmd == "trim":
        return cmd_trim(args)
    if args.cmd == "extract-scenes":
        return cmd_extract_scenes(args)
    if args.cmd == "sample-frames":
        return cmd_sample_frames(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
