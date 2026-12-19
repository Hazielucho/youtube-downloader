"""Simple YouTube Terminal Downloader.

Fetches available formats and qualities (from lowest to highest) for a YouTube URL,
prompts for format, quality, and output filename, and saves the file to a
'Saved Videos' folder next to this script.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import yt_dlp
except ImportError:
    print("Error: 'yt-dlp' is not installed.")
    print("Install dependencies with: pip install -r requirements.txt")
    sys.exit(1)


SCRIPT_DIR = Path(__file__).resolve().parent
SAVE_DIR = SCRIPT_DIR / "Saved Videos"

MP3_BITRATES = [64, 128, 192, 256, 320]
INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


@dataclass
class QualityOption:
    """Represents a single downloadable quality choice for a format."""

    label: str
    sort_key: tuple[int, int]
    details: str
    format_spec: str
    output_ext: str
    is_mp3: bool = False
    mp3_bitrate: int | None = None


@dataclass
class FormatGroup:
    """Represents a selectable format (e.g., mp4 video, mp3 audio) and its qualities."""

    key: str
    ext: str
    kind: str  # "Video + Audio" or "Audio only"
    qualities: list[QualityOption]

    @property
    def summary(self) -> str:
        if not self.qualities:
            return "No qualities available"
        lowest = self.qualities[0].label
        highest = self.qualities[-1].label
        count = len(self.qualities)
        unit = "quality" if count == 1 else "qualities"
        if lowest == highest:
            return f"{lowest} ({count} {unit})"
        return f"{lowest} to {highest} ({count} {unit})"


def find_ffmpeg() -> str | None:
    """Locate an ffmpeg binary from system PATH or imageio-ffmpeg."""
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    try:
        import imageio_ffmpeg  # type: ignore[import-not-found]

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def find_js_runtimes() -> dict[str, dict[str, str]]:
    """Locate a JavaScript runtime (Deno preferred) for YouTube JS challenges."""
    runtimes: dict[str, dict[str, str]] = {}

    # 1. Deno from pip package (yt-dlp[default,deno]), venv Scripts, or system PATH
    deno_path: str | None = None
    try:
        import deno  # type: ignore[import-not-found]

        deno_path = deno.find_deno_bin()
    except Exception:
        deno_path = None

    if not deno_path:
        venv_deno = Path(sys.executable).resolve().parent / (
            "deno.exe" if os.name == "nt" else "deno"
        )
        if venv_deno.exists():
            deno_path = str(venv_deno)
        else:
            deno_path = shutil.which("deno")

    if deno_path:
        runtimes["deno"] = {"path": deno_path}
        return runtimes

    # 2. Fallback to other runtimes supported by yt-dlp
    for name in ("node", "bun", "qjs"):
        found = shutil.which(name)
        if found:
            key = "quickjs" if name == "qjs" else name
            runtimes[key] = {"path": found}
            break

    return runtimes


def _is_direct_http(fmt: dict[str, Any]) -> bool:
    """Return True for direct HTTPS streams (preferred over fragmented HLS)."""
    proto = str(fmt.get("protocol") or "").lower()
    return proto in ("https", "http")


def format_duration(seconds: int | float | None) -> str:
    """Convert seconds into HH:MM:SS or MM:SS."""
    if not seconds:
        return "Unknown"
    total = int(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_size(num_bytes: int | float | None) -> str:
    """Format byte count into a human-readable string."""
    if not num_bytes or num_bytes <= 0:
        return "size unknown"
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024.0 or unit == "GB":
            return f"~{size:.1f} {unit}"
        size /= 1024.0
    return "size unknown"


def estimate_stream_bytes(fmt: dict[str, Any], duration: float | None) -> int | None:
    """Return exact, approximate, or bitrate-estimated size in bytes."""
    size = fmt.get("filesize") or fmt.get("filesize_approx")
    if size:
        return int(size)
    tbr = fmt.get("tbr") or fmt.get("abr") or fmt.get("vbr")
    if tbr and duration:
        return int((float(tbr) * 1000 / 8) * float(duration))
    return None


def sanitize_filename(name: str, fallback: str = "youtube_download") -> str:
    """Remove characters that are invalid in Windows/macOS/Linux filenames."""
    cleaned = INVALID_FILENAME_CHARS.sub("_", name).strip(" .")
    return cleaned or fallback


def _video_codec_rank(vcodec: str, ext: str) -> int:
    """Prefer widely compatible codecs (e.g., H.264/avc1 for MP4, VP9 for WebM)."""
    codec = (vcodec or "").lower()
    if ext == "mp4":
        if codec.startswith("avc1"):
            return 3
        if codec.startswith("hev1") or codec.startswith("hvc1"):
            return 2
        if codec.startswith("av01"):
            return 1
        return 0
    if ext == "webm":
        if codec.startswith("vp9") or codec.startswith("vp09"):
            return 3
        if codec.startswith("av01"):
            return 2
        return 1
    return 0


def build_format_groups(
    info: dict[str, Any], ffmpeg_available: bool
) -> list[FormatGroup]:
    """Inspect yt-dlp metadata and build available FormatGroups sorted lowest -> highest."""
    raw_formats: list[dict[str, Any]] = info.get("formats") or []
    duration = info.get("duration")

    # Separate usable video and audio streams (skip storyboards/mhtml)
    video_streams: list[dict[str, Any]] = []
    audio_streams: list[dict[str, Any]] = []

    for f in raw_formats:
        ext = (f.get("ext") or "").lower()
        vcodec = f.get("vcodec") or "none"
        acodec = f.get("acodec") or "none"

        if not ext or ext == "mhtml":
            continue

        has_video = vcodec != "none" and f.get("height")
        has_audio = acodec != "none"

        if has_video:
            # Without ffmpeg, we can only download progressive (video+audio) streams
            if ffmpeg_available or has_audio:
                video_streams.append(f)
        elif has_audio:
            audio_streams.append(f)

    # Identify best audio stream per container for accurate size estimates & merging
    best_audio_by_ext: dict[str, dict[str, Any]] = {}
    for a in audio_streams:
        a_ext = (a.get("ext") or "").lower()
        prev = best_audio_by_ext.get(a_ext)
        if prev is None or (a.get("abr") or 0) > (prev.get("abr") or 0):
            best_audio_by_ext[a_ext] = a

    overall_best_audio = max(
        audio_streams, key=lambda a: float(a.get("abr") or 0), default=None
    )

    groups: list[FormatGroup] = []

    # 1) Build video format groups (e.g., mp4, webm, etc.)
    video_exts = sorted(
        {str(f["ext"]).lower() for f in video_streams},
        key=lambda e: (0 if e == "mp4" else 1 if e == "webm" else 2, e),
    )

    for v_ext in video_exts:
        ext_streams = [f for f in video_streams if str(f["ext"]).lower() == v_ext]
        # Deduplicate by (height, fps_bucket) keeping the most compatible / highest bitrate stream
        best_per_res: dict[tuple[int, int], dict[str, Any]] = {}

        for f in ext_streams:
            height = int(f["height"])
            fps = int(round(float(f.get("fps") or 30)))
            fps_bucket = fps if fps > 30 else 30
            key = (height, fps_bucket)

            existing = best_per_res.get(key)
            if existing is None:
                best_per_res[key] = f
            else:
                new_score = (
                    1 if (f.get("acodec") not in (None, "none") and not ffmpeg_available) else 0,
                    _video_codec_rank(str(f.get("vcodec") or ""), v_ext),
                    1 if _is_direct_http(f) else 0,
                    float(f.get("tbr") or 0),
                )
                old_score = (
                    1 if (existing.get("acodec") not in (None, "none") and not ffmpeg_available) else 0,
                    _video_codec_rank(str(existing.get("vcodec") or ""), v_ext),
                    1 if _is_direct_http(existing) else 0,
                    float(existing.get("tbr") or 0),
                )
                if new_score > old_score:
                    best_per_res[key] = f

        qualities: list[QualityOption] = []
        for (height, fps_bucket), f in sorted(best_per_res.items()):
            fps = int(round(float(f.get("fps") or 30)))
            has_audio = (f.get("acodec") or "none") != "none"
            fmt_id = str(f["format_id"])

            label = f"{height}p{fps}" if fps > 30 else f"{height}p"
            vid_bytes = estimate_stream_bytes(f, duration)

            if has_audio:
                format_spec = fmt_id
                total_bytes = vid_bytes
            else:
                # Pair DASH video with best matching audio stream
                if v_ext == "mp4":
                    format_spec = f"{fmt_id}+bestaudio[ext=m4a]/{fmt_id}+bestaudio"
                    paired_audio = best_audio_by_ext.get("m4a") or overall_best_audio
                elif v_ext == "webm":
                    format_spec = f"{fmt_id}+bestaudio[ext=webm]/{fmt_id}+bestaudio"
                    paired_audio = best_audio_by_ext.get("webm") or overall_best_audio
                else:
                    format_spec = f"{fmt_id}+bestaudio"
                    paired_audio = overall_best_audio

                aud_bytes = (
                    estimate_stream_bytes(paired_audio, duration)
                    if paired_audio
                    else None
                )
                total_bytes = (
                    (vid_bytes + aud_bytes)
                    if (vid_bytes and aud_bytes)
                    else (vid_bytes or aud_bytes)
                )

            details = f"{fps}fps | {format_size(total_bytes)}"
            qualities.append(
                QualityOption(
                    label=label,
                    sort_key=(height, fps),
                    details=details,
                    format_spec=format_spec,
                    output_ext=v_ext,
                )
            )

        if qualities:
            groups.append(
                FormatGroup(
                    key=f"video_{v_ext}",
                    ext=v_ext,
                    kind="Video + Audio",
                    qualities=qualities,
                )
            )

    # 2) Build MP3 (Audio only) group when ffmpeg is available
    if ffmpeg_available and audio_streams:
        mp3_qualities: list[QualityOption] = []
        for kbps in MP3_BITRATES:
            est_bytes = int((kbps * 1000 / 8) * float(duration)) if duration else None
            mp3_qualities.append(
                QualityOption(
                    label=f"{kbps} kbps",
                    sort_key=(kbps, 0),
                    details=f"MP3 audio | {format_size(est_bytes)}",
                    format_spec="bestaudio/best",
                    output_ext="mp3",
                    is_mp3=True,
                    mp3_bitrate=kbps,
                )
            )
        groups.append(
            FormatGroup(
                key="audio_mp3",
                ext="mp3",
                kind="Audio only",
                qualities=mp3_qualities,
            )
        )

    # 3) Build native audio format groups (e.g., m4a, webm/opus)
    audio_exts = sorted(
        {str(f["ext"]).lower() for f in audio_streams},
        key=lambda e: (0 if e == "m4a" else 1 if e == "webm" else 2, e),
    )

    for a_ext in audio_exts:
        ext_streams = [f for f in audio_streams if str(f["ext"]).lower() == a_ext]
        best_per_abr: dict[int, dict[str, Any]] = {}

        for f in ext_streams:
            abr = int(round(float(f.get("abr") or f.get("tbr") or 0)))
            if abr <= 0:
                continue
            existing = best_per_abr.get(abr)
            if existing is None:
                best_per_abr[abr] = f
            else:
                new_score = (
                    1 if _is_direct_http(f) else 0,
                    0 if str(f.get("format_id") or "").endswith("-drc") else 1,
                    float(f.get("abr") or 0),
                )
                old_score = (
                    1 if _is_direct_http(existing) else 0,
                    0 if str(existing.get("format_id") or "").endswith("-drc") else 1,
                    float(existing.get("abr") or 0),
                )
                if new_score > old_score:
                    best_per_abr[abr] = f

        qualities = []
        for abr, f in sorted(best_per_abr.items()):
            aud_bytes = estimate_stream_bytes(f, duration)
            acodec = str(f.get("acodec") or a_ext)
            qualities.append(
                QualityOption(
                    label=f"{abr} kbps",
                    sort_key=(abr, 0),
                    details=f"{acodec} | {format_size(aud_bytes)}",
                    format_spec=str(f["format_id"]),
                    output_ext=a_ext,
                )
            )

        if qualities:
            groups.append(
                FormatGroup(
                    key=f"audio_{a_ext}",
                    ext=a_ext,
                    kind="Audio only",
                    qualities=qualities,
                )
            )

    return groups


def prompt_choice(prompt_text: str, count: int) -> int:
    """Prompt the user to pick a 1-based index from 1..count."""
    while True:
        raw = input(prompt_text).strip()
        if raw.isdigit():
            idx = int(raw)
            if 1 <= idx <= count:
                return idx - 1
        print(f"Please enter a number between 1 and {count}.")


def prompt_filename(default_title: str, ext: str) -> str:
    """Ask the user for the output filename (without extension) and sanitize it."""
    default_clean = sanitize_filename(default_title)
    while True:
        raw = input(
            f"\nEnter file name to save as (press Enter for '{default_clean}'): "
        ).strip()

        chosen = default_clean if not raw else raw
        # Strip trailing extension if the user typed it manually (e.g. "song.mp3")
        if chosen.lower().endswith(f".{ext.lower()}"):
            chosen = chosen[: -(len(ext) + 1)]

        clean_name = sanitize_filename(chosen, fallback=default_clean)
        target_path = SAVE_DIR / f"{clean_name}.{ext}"

        if target_path.exists():
            answer = input(
                f"'{target_path.name}' already exists in 'Saved Videos'. Overwrite? (y/n): "
            ).strip().lower()
            if answer not in ("y", "yes"):
                continue

        return clean_name


def make_progress_hook():
    """Create a terminal progress bar callback for yt-dlp."""
    last_phase = {"merging": False}

    def hook(status: dict[str, Any]) -> None:
        state = status.get("status")
        if state == "downloading":
            total = status.get("total_bytes") or status.get("total_bytes_estimate") or 0
            downloaded = status.get("downloaded_bytes") or 0
            speed = status.get("speed")
            speed_str = f"{format_size(speed).lstrip('~')}/s" if speed else "..."

            if total > 0:
                pct = min(100.0, (downloaded / total) * 100.0)
                filled = int(pct // 5)
                bar = "=" * filled + " " * (20 - filled)
                line = (
                    f"\r[{bar}] {pct:5.1f}% | "
                    f"{format_size(downloaded).lstrip('~')} / {format_size(total).lstrip('~')} | "
                    f"{speed_str}   "
                )
            else:
                line = f"\rDownloaded {format_size(downloaded).lstrip('~')} | {speed_str}   "

            print(line, end="", flush=True)
        elif state == "finished":
            print("\r[====================] 100.0% | Download complete!                      ")
            if not last_phase["merging"]:
                last_phase["merging"] = True

    return hook


def fetch_video_info(
    url: str, js_runtimes: dict[str, dict[str, str]] | None = None
) -> dict[str, Any]:
    """Retrieve metadata and available streams for a YouTube URL."""
    ydl_opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
    }
    if js_runtimes:
        ydl_opts["js_runtimes"] = js_runtimes

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
        if not info:
            raise RuntimeError("Could not retrieve video information.")
        return info


def download_selection(
    url: str,
    quality: QualityOption,
    filename_stem: str,
    ffmpeg_path: str | None,
    js_runtimes: dict[str, dict[str, str]] | None = None,
) -> Path:
    """Download the chosen format/quality into SAVE_DIR and return the final file path."""
    SAVE_DIR.mkdir(parents=True, exist_ok=True)
    outtmpl = str(SAVE_DIR / f"{filename_stem}.%(ext)s")

    ydl_opts: dict[str, Any] = {
        "format": quality.format_spec,
        "outtmpl": outtmpl,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "overwrites": True,
        "retries": 3,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 4,
        "progress_hooks": [make_progress_hook()],
    }

    if ffmpeg_path:
        ydl_opts["ffmpeg_location"] = ffmpeg_path
    if js_runtimes:
        ydl_opts["js_runtimes"] = js_runtimes

    if quality.is_mp3:
        ydl_opts["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": str(quality.mp3_bitrate or 192),
            }
        ]
    elif "+" in quality.format_spec:
        ydl_opts["merge_output_format"] = quality.output_ext

    print(f"\nDownloading '{filename_stem}.{quality.output_ext}' ({quality.label})...")
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        ydl.download([url])

    expected_path = SAVE_DIR / f"{filename_stem}.{quality.output_ext}"
    if expected_path.exists():
        return expected_path

    # Fallback: locate the created file if container differed slightly
    matches = sorted(SAVE_DIR.glob(f"{filename_stem}.*"), key=os.path.getmtime, reverse=True)
    return matches[0] if matches else expected_path


def run_once(
    ffmpeg_path: str | None, js_runtimes: dict[str, dict[str, str]]
) -> bool:
    """Run one interactive download session. Return False to quit."""
    url = input("\nEnter YouTube URL (or 'q' to quit): ").strip()
    if not url or url.lower() in ("q", "quit", "exit"):
        return False

    print("\nFetching video information...")
    try:
        info = fetch_video_info(url, js_runtimes=js_runtimes)
    except Exception as exc:
        print(f"Failed to fetch video info: {exc}")
        return True

    title = str(info.get("title") or "Untitled Video")
    channel = str(info.get("uploader") or info.get("channel") or "Unknown")
    duration = format_duration(info.get("duration"))

    print("\n" + "-" * 50)
    print(f"Title:    {title}")
    print(f"Channel:  {channel}")
    print(f"Duration: {duration}")
    print("-" * 50)

    groups = build_format_groups(info, ffmpeg_available=ffmpeg_path is not None)
    if not groups:
        print("No downloadable formats were found for this video.")
        return True

    # Step 1: Display and choose format
    print("\nAvailable Formats:")
    for idx, group in enumerate(groups, start=1):
        print(f"  {idx}. {group.ext:<5} ({group.kind:<13}) - {group.summary}")

    format_idx = prompt_choice(f"\nSelect a format (1-{len(groups)}): ", len(groups))
    selected_group = groups[format_idx]

    # Step 2: Display and choose quality (lowest -> highest)
    print(
        f"\nAvailable Qualities for {selected_group.ext.upper()} "
        f"({selected_group.kind}) [lowest -> highest]:"
    )
    for idx, q in enumerate(selected_group.qualities, start=1):
        print(f"  {idx}. {q.label:<10} ({q.details})")

    quality_idx = prompt_choice(
        f"\nSelect a quality (1-{len(selected_group.qualities)}): ",
        len(selected_group.qualities),
    )
    selected_quality = selected_group.qualities[quality_idx]

    # Step 3: Ask for the file name
    filename_stem = prompt_filename(title, selected_quality.output_ext)

    # Step 4: Download to "Saved Videos"
    try:
        if selected_quality.is_mp3 or "+" in selected_quality.format_spec:
            print("Note: Video/audio merging or MP3 conversion will run automatically after download.")
        saved_path = download_selection(
            url, selected_quality, filename_stem, ffmpeg_path, js_runtimes=js_runtimes
        )
        print(f"\nSaved successfully to:\n  {saved_path}")
    except Exception as exc:
        print(f"\nDownload failed: {exc}")

    return True


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    SAVE_DIR.mkdir(parents=True, exist_ok=True)
    ffmpeg_path = find_ffmpeg()
    js_runtimes = find_js_runtimes()

    print("=" * 50)
    print("         YouTube Terminal Downloader")
    print("=" * 50)
    print(f"Save folder: {SAVE_DIR}")
    if ffmpeg_path:
        print("FFmpeg:      Available (HD video merging & MP3 enabled)")
    else:
        print(
            "FFmpeg:      Not found (limited to standard resolutions; "
            "install 'imageio-ffmpeg' or FFmpeg for 1080p+ & MP3)"
        )
    if js_runtimes:
        runtime_names = ", ".join(js_runtimes.keys())
        print(f"JS Runtime:  Available ({runtime_names})")
    else:
        print(
            "JS Runtime:  Not found (some HD/audio downloads may fail with 403; "
            "run: pip install -r requirements.txt)"
        )

    while True:
        try:
            keep_going = run_once(ffmpeg_path, js_runtimes)
            if not keep_going:
                print("\nGoodbye!")
                break
            again = input("\nDownload another video? (y/n): ").strip().lower()
            if again not in ("y", "yes"):
                print("\nGoodbye!")
                break
        except KeyboardInterrupt:
            print("\n\nCancelled. Goodbye!")
            break


if __name__ == "__main__":
    main()
