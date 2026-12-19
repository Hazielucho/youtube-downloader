"""Simple YouTube Terminal Downloader.

Fetches available formats and qualities (from lowest to highest) for a YouTube URL,
prompts for format, quality, and output filename, and saves the file to a
'Saved Videos' folder next to this script.
"""

from __future__ import annotations

import importlib
import importlib.metadata
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any


SCRIPT_DIR = Path(__file__).resolve().parent
SAVE_DIR = SCRIPT_DIR / "Saved Videos"
REQUIREMENTS_FILE = SCRIPT_DIR / "requirements.txt"
DEFAULT_REQUIREMENTS = (
    "yt-dlp[default,deno]>=2026.1.0",
    "imageio-ffmpeg>=0.5.1",
)
PYPI_TIMEOUT_SECONDS = 4.0

MP3_BITRATES = [64, 128, 192, 256, 320]
INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
REQUIREMENT_LINE_RE = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[([^\]]+)\])?(.*)$"
)
VERSION_RE = re.compile(
    r"^\s*(?:(\d+)!)?(\d+(?:\.\d+)*)"
    r"(?:[-._]?(a|alpha|b|beta|c|rc|pre|preview)[-._]?(\d*))?"
    r"(?:[-._]?(?:post|rev|r)[-._]?(\d*))?"
    r"(?:[-._]?dev[-._]?(\d*))?\s*$",
    re.IGNORECASE,
)

CANCEL_COMMANDS = {"c", "cancel", "q", "quit", "exit"}
BACK_COMMANDS = {"b", "back"}


class DownloadCancelled(Exception):
    """Raised when the user cancels or aborts the current download session."""

    def __init__(self, cleaned_files: int = 0) -> None:
        super().__init__("Download cancelled")
        self.cleaned_files = cleaned_files


class StepBack(Exception):
    """Raised when the user chooses to return to the previous selection step."""


def _import_yt_dlp() -> Any | None:
    """Import yt_dlp lazily so dependency checks and upgrades can run first."""
    try:
        import yt_dlp

        return yt_dlp
    except ImportError:
        return None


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


@dataclass
class DependencySpec:
    """Represents a required package parsed from requirements.txt (or its key extras)."""

    name: str
    specifier: str = ""
    raw: str = ""
    is_extra: bool = False
    parent: str | None = None
    parent_extra: str | None = None
    allow_independent_upgrade: bool = False


@dataclass
class DependencyCheckResult:
    """Result of checking a dependency's installed and latest available versions."""

    spec: DependencySpec
    installed: str | None
    latest: str | None
    status: str
    needs_update: bool
    message: str


def _normalize_pkg_name(name: str) -> str:
    """Normalize a Python package distribution name per PEP 503."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _parse_version_key(version_str: str) -> tuple[Any, ...] | None:
    """Parse a PEP 440-like version string into a comparable tuple."""
    match = VERSION_RE.match(version_str.split("+", 1)[0])
    if not match:
        return None

    epoch = int(match.group(1) or 0)
    release = [int(part) for part in match.group(2).split(".")]
    while len(release) > 1 and release[-1] == 0:
        release.pop()

    pre_tag = (match.group(3) or "").lower()
    pre_num = int(match.group(4) or 0) if pre_tag else 0
    post_raw = match.group(5)
    dev_raw = match.group(6)

    if pre_tag in ("a", "alpha"):
        pre_rank = -3
    elif pre_tag in ("b", "beta"):
        pre_rank = -2
    elif pre_tag in ("c", "rc", "pre", "preview"):
        pre_rank = -1
    else:
        pre_rank = 0

    if pre_tag:
        stage = (pre_rank, pre_num, -1 if dev_raw is not None else 0, int(dev_raw or 0))
    elif dev_raw is not None:
        stage = (-4, 0, -1, int(dev_raw or 0))
    elif post_raw is not None:
        stage = (1, int(post_raw or 0), 0, 0)
    else:
        stage = (0, 0, 0, 0)

    return (epoch, tuple(release), stage)


def compare_versions(v1: str, v2: str) -> int:
    """Compare two version strings: return -1 if v1 < v2, 0 if equal, 1 if v1 > v2."""
    k1 = _parse_version_key(v1)
    k2 = _parse_version_key(v2)
    if k1 is not None and k2 is not None:
        return -1 if k1 < k2 else (1 if k1 > k2 else 0)
    s1, s2 = v1.strip(), v2.strip()
    return -1 if s1 < s2 else (1 if s1 > s2 else 0)


def version_satisfies(installed: str, specifier: str) -> bool:
    """Check whether an installed version satisfies a comma-separated PEP 440 specifier."""
    if not specifier.strip():
        return True

    for clause in specifier.split(","):
        clause = clause.strip()
        if not clause:
            continue
        match = re.match(r"^(===|==|!=|>=|<=|~=|>|<)\s*(.+)$", clause)
        if not match:
            continue
        op, target = match.group(1), match.group(2).strip()

        if op in ("==", "!=") and target.endswith(".*"):
            prefix = [int(p) for p in target[:-2].split(".") if p.isdigit()]
            inst_key = _parse_version_key(installed)
            if inst_key is not None and prefix:
                inst_release = list(inst_key[1])
                while len(inst_release) < len(prefix):
                    inst_release.append(0)
                matches = inst_release[: len(prefix)] == prefix
            else:
                matches = installed.startswith(target[:-1])
            if (op == "==" and not matches) or (op == "!=" and matches):
                return False
            continue

        if op == "~=":
            if compare_versions(installed, target) < 0:
                return False
            parts = [int(p) for p in target.split(".") if p.isdigit()]
            if len(parts) >= 2:
                upper_parts = parts[:-1]
                upper_parts[-1] += 1
                upper = ".".join(str(p) for p in upper_parts)
                if compare_versions(installed, upper) >= 0:
                    return False
            continue

        if op == "===":
            if installed.strip() != target:
                return False
            continue

        cmp_val = compare_versions(installed, target)
        if op == "==" and cmp_val != 0:
            return False
        if op == "!=" and cmp_val == 0:
            return False
        if op == ">=" and cmp_val < 0:
            return False
        if op == "<=" and cmp_val > 0:
            return False
        if op == ">" and cmp_val <= 0:
            return False
        if op == "<" and cmp_val >= 0:
            return False

    return True


def _is_exact_pin(specifier: str) -> bool:
    """Return True if a specifier pins an exact version (e.g. '==0.9.0')."""
    for clause in specifier.split(","):
        clause = clause.strip()
        if clause.startswith("==") and not clause.endswith(".*"):
            return True
    return False


def parse_requirements(req_path: Path = REQUIREMENTS_FILE) -> list[DependencySpec]:
    """Parse package requirements from requirements.txt (falling back to defaults)."""
    if req_path.exists():
        lines = req_path.read_text(encoding="utf-8").splitlines()
    else:
        lines = list(DEFAULT_REQUIREMENTS)

    specs: list[DependencySpec] = []
    seen: set[str] = set()

    def _add(spec: DependencySpec) -> None:
        norm = _normalize_pkg_name(spec.name)
        if norm not in seen:
            seen.add(norm)
            specs.append(spec)

    for raw_line in lines:
        line = raw_line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        req_part = line.split(";", 1)[0].strip()
        match = REQUIREMENT_LINE_RE.match(req_part)
        if not match:
            continue

        pkg_name = match.group(1)
        extras_raw = match.group(2) or ""
        extras = {e.strip().lower() for e in extras_raw.split(",") if e.strip()}
        specifier = match.group(3).strip()

        _add(
            DependencySpec(
                name=pkg_name,
                specifier=specifier,
                raw=req_part,
                is_extra=False,
            )
        )

        # Include critical runtime extras declared on yt-dlp (e.g. yt-dlp[default,deno])
        if _normalize_pkg_name(pkg_name) == "yt-dlp":
            if "default" in extras:
                _add(
                    DependencySpec(
                        name="yt-dlp-ejs",
                        raw="yt-dlp-ejs",
                        is_extra=True,
                        parent=pkg_name,
                        parent_extra="default",
                    )
                )
            if "deno" in extras:
                _add(
                    DependencySpec(
                        name="deno",
                        raw="deno",
                        is_extra=True,
                        parent=pkg_name,
                        parent_extra="deno",
                        allow_independent_upgrade=True,
                    )
                )

    return specs


def get_installed_version(package_name: str) -> str | None:
    """Return the installed version of a Python distribution, or None if missing."""
    try:
        return importlib.metadata.version(package_name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _get_parent_specifier(
    parent_package: str, child_package: str, parent_extra: str | None = None
) -> str:
    """Inspect a parent package's Requires-Dist metadata for a child's version constraint."""
    try:
        requires = importlib.metadata.requires(parent_package) or []
    except importlib.metadata.PackageNotFoundError:
        return ""

    target_norm = _normalize_pkg_name(child_package)
    for entry in requires:
        req_part, _, marker = entry.partition(";")
        match = REQUIREMENT_LINE_RE.match(req_part.strip())
        if not match:
            continue
        if _normalize_pkg_name(match.group(1)) != target_norm:
            continue
        if parent_extra:
            extra_match = re.search(r"""extra\s*==\s*['"]([^'"]+)['"]""", marker)
            if extra_match and extra_match.group(1).strip().lower() != parent_extra.lower():
                continue
        return match.group(3).strip()
    return ""


def _build_ssl_context() -> ssl.SSLContext:
    """Create a verified SSLContext using certifi or system CA certs (fixes macOS Python.org SSL)."""
    try:
        import certifi  # type: ignore[import-not-found]

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass

    if sys.platform == "darwin":
        macos_cert = Path("/etc/ssl/cert.pem")
        if macos_cert.exists():
            return ssl.create_default_context(cafile=str(macos_cert))

    return ssl.create_default_context()


def fetch_latest_pypi_version(
    package_name: str,
    timeout: float = PYPI_TIMEOUT_SECONDS,
    ssl_context: ssl.SSLContext | None = None,
) -> str | None:
    """Query PyPI JSON API for the latest published version of a package."""
    url = f"https://pypi.org/pypi/{package_name}/json"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "youtube-terminal-downloader/1.0",
        },
    )
    context = ssl_context or _build_ssl_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=context) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            version = data.get("info", {}).get("version")
            return str(version) if version else None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None


def upgrade_dependencies(
    req_path: Path = REQUIREMENTS_FILE, extra_packages: list[str] | None = None
) -> bool:
    """Upgrade required dependencies using pip in the active Python environment."""
    cmd = [sys.executable, "-m", "pip", "install", "--upgrade"]
    if req_path.exists():
        cmd.extend(["-r", str(req_path)])
    else:
        cmd.extend(DEFAULT_REQUIREMENTS)

    if extra_packages:
        cmd.extend(extra_packages)

    print("\nUpdating dependencies...", flush=True)
    try:
        completed = subprocess.run(cmd, check=False)
    except OSError as exc:
        print(f"Failed to run pip: {exc}")
        return False

    if completed.returncode == 0:
        importlib.invalidate_caches()
        print("Dependencies updated successfully!\n")
        return True

    print(
        "\nAutomatic update failed. Please run manually:\n"
        "  pip install --upgrade -r requirements.txt\n"
    )
    return False


def check_dependencies(
    req_path: Path = REQUIREMENTS_FILE, interactive: bool = True
) -> list[DependencyCheckResult]:
    """Check installed versions of required packages against requirements.txt and PyPI."""
    specs = parse_requirements(req_path)
    if not specs:
        return []

    print("\nChecking dependencies...")

    effective_specs: dict[str, str] = {}
    pinned_flags: dict[str, bool] = {}
    for spec in specs:
        eff = spec.specifier
        if not eff and spec.parent:
            eff = _get_parent_specifier(spec.parent, spec.name, spec.parent_extra)
        effective_specs[spec.name] = eff
        pinned_flags[spec.name] = _is_exact_pin(eff)

    # Fetch PyPI latest versions concurrently for non-pinned packages
    to_fetch = [spec.name for spec in specs if not pinned_flags[spec.name]]
    results: list[DependencyCheckResult] = []
    results_by_norm: dict[str, DependencyCheckResult] = {}

    with ThreadPoolExecutor(max_workers=max(1, min(4, len(to_fetch)))) as pool:
        futures = {
            name: pool.submit(fetch_latest_pypi_version, name) for name in to_fetch
        }

        for spec in specs:
            print(f"  Checking version of: {spec.name} ... ", end="", flush=True)
            installed = get_installed_version(spec.name)
            eff_spec = effective_specs[spec.name]
            is_pinned = pinned_flags[spec.name]
            latest = futures[spec.name].result() if spec.name in futures else None

            if installed is None:
                msg = f"not installed (latest: {latest})" if latest else "not installed"
                res = DependencyCheckResult(
                    spec=spec,
                    installed=None,
                    latest=latest,
                    status="missing",
                    needs_update=True,
                    message=msg,
                )
            elif is_pinned:
                if version_satisfies(installed, eff_spec):
                    parent_res = (
                        results_by_norm.get(_normalize_pkg_name(spec.parent))
                        if spec.parent
                        else None
                    )
                    if parent_res and parent_res.needs_update:
                        msg = f"{installed} (pinned by {spec.parent})"
                        status = "pinned"
                    else:
                        msg = f"{installed} (up to date)"
                        status = "up_to_date"
                    res = DependencyCheckResult(
                        spec=spec,
                        installed=installed,
                        latest=None,
                        status=status,
                        needs_update=False,
                        message=msg,
                    )
                else:
                    res = DependencyCheckResult(
                        spec=spec,
                        installed=installed,
                        latest=None,
                        status="below_required",
                        needs_update=True,
                        message=f"{installed} (required: {eff_spec})",
                    )
            else:
                spec_ok = version_satisfies(installed, eff_spec) if eff_spec else True
                if latest is not None:
                    if compare_versions(installed, latest) < 0:
                        res = DependencyCheckResult(
                            spec=spec,
                            installed=installed,
                            latest=latest,
                            status="update_available",
                            needs_update=True,
                            message=f"{installed} (update available: {latest})",
                        )
                    elif not spec_ok:
                        res = DependencyCheckResult(
                            spec=spec,
                            installed=installed,
                            latest=latest,
                            status="below_required",
                            needs_update=True,
                            message=f"{installed} (required: {eff_spec})",
                        )
                    else:
                        res = DependencyCheckResult(
                            spec=spec,
                            installed=installed,
                            latest=latest,
                            status="up_to_date",
                            needs_update=False,
                            message=f"{installed} (up to date)",
                        )
                else:
                    if not spec_ok:
                        res = DependencyCheckResult(
                            spec=spec,
                            installed=installed,
                            latest=None,
                            status="below_required",
                            needs_update=True,
                            message=f"{installed} (below required {eff_spec})",
                        )
                    else:
                        res = DependencyCheckResult(
                            spec=spec,
                            installed=installed,
                            latest=None,
                            status="offline",
                            needs_update=False,
                            message=f"{installed} (could not check PyPI)",
                        )

            print(res.message)
            results.append(res)
            results_by_norm[_normalize_pkg_name(spec.name)] = res

    outdated = [r for r in results if r.needs_update]
    if outdated:
        print("\nSome dependencies are missing or outdated.")
        if interactive:
            try:
                answer = input("Update now using pip? (y/n): ").strip().lower()
            except EOFError:
                answer = "n"

            if answer in ("y", "yes"):
                extra_to_upgrade = [
                    r.spec.name
                    for r in outdated
                    if r.spec.allow_independent_upgrade and not pinned_flags[r.spec.name]
                ]
                upgrade_dependencies(req_path, extra_packages=extra_to_upgrade)
            else:
                print(
                    "Skipping update. You can update manually anytime with:\n"
                    "  pip install --upgrade -r requirements.txt\n"
                )
        else:
            print("Run: pip install --upgrade -r requirements.txt\n")
    else:
        print()

    return results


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


def prompt_choice(
    prompt_text: str,
    count: int,
    allow_cancel: bool = True,
    allow_back: bool = False,
) -> int:
    """Prompt the user to pick a 1-based index from 1..count, or cancel/go back."""
    while True:
        raw = input(prompt_text).strip()
        lower = raw.lower()
        if allow_cancel and lower in CANCEL_COMMANDS:
            raise DownloadCancelled()
        if allow_back and lower in BACK_COMMANDS:
            raise StepBack()
        if raw.isdigit():
            idx = int(raw)
            if 1 <= idx <= count:
                return idx - 1
        hints = [f"a number between 1 and {count}"]
        if allow_back:
            hints.append("'b' to go back")
        if allow_cancel:
            hints.append("'c' to cancel")
        print(f"Please enter {', '.join(hints)}.")


def prompt_filename(
    default_title: str,
    ext: str,
    allow_cancel: bool = True,
    allow_back: bool = False,
) -> str:
    """Ask the user for the output filename (without extension) and sanitize it."""
    default_clean = sanitize_filename(default_title)
    extras: list[str] = [f"press Enter for '{default_clean}'"]
    if allow_back:
        extras.append("'b' to go back")
    if allow_cancel:
        extras.append("'c' to cancel")
    hint_str = ", ".join(extras)

    while True:
        raw = input(f"\nEnter file name to save as ({hint_str}): ").strip()
        lower = raw.lower()
        if allow_cancel and lower in CANCEL_COMMANDS:
            raise DownloadCancelled()
        if allow_back and lower in BACK_COMMANDS:
            raise StepBack()

        chosen = default_clean if not raw else raw
        # Strip trailing extension if the user typed it manually (e.g. "song.mp3")
        if chosen.lower().endswith(f".{ext.lower()}"):
            chosen = chosen[: -(len(ext) + 1)]

        clean_name = sanitize_filename(chosen, fallback=default_clean)
        target_path = SAVE_DIR / f"{clean_name}.{ext}"

        if target_path.exists():
            overwrite_prompt = (
                f"'{target_path.name}' already exists in 'Saved Videos'. "
                "Overwrite? (y/n/c to cancel): "
                if allow_cancel
                else f"'{target_path.name}' already exists in 'Saved Videos'. Overwrite? (y/n): "
            )
            answer = input(overwrite_prompt).strip().lower()
            if allow_cancel and answer in CANCEL_COMMANDS:
                raise DownloadCancelled()
            if answer not in ("y", "yes"):
                continue

        return clean_name


def _cleanup_partial_files(filename_stem: str, before_files: set[Path]) -> int:
    """Remove newly created partial/temp files left by a cancelled download."""
    removed = 0
    if not SAVE_DIR.exists():
        return 0
    for path in list(SAVE_DIR.iterdir()):
        if path in before_files or not path.is_file():
            continue
        if path.name.startswith(f"{filename_stem}."):
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
    return removed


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
    yt_dlp = _import_yt_dlp()
    if yt_dlp is None:
        raise RuntimeError(
            "'yt-dlp' is not installed. Run: pip install -r requirements.txt"
        )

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
    yt_dlp = _import_yt_dlp()
    if yt_dlp is None:
        raise RuntimeError(
            "'yt-dlp' is not installed. Run: pip install -r requirements.txt"
        )

    SAVE_DIR.mkdir(parents=True, exist_ok=True)
    before_files = set(SAVE_DIR.iterdir())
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

    print(
        f"\nDownloading '{filename_stem}.{quality.output_ext}' ({quality.label})... "
        "(Press Ctrl+C to cancel)"
    )
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([url])
    except KeyboardInterrupt as exc:
        cleaned = _cleanup_partial_files(filename_stem, before_files)
        raise DownloadCancelled(cleaned_files=cleaned) from exc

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

    print("\nFetching video information... (Press Ctrl+C to cancel)")
    try:
        info = fetch_video_info(url, js_runtimes=js_runtimes)
    except KeyboardInterrupt:
        print("\nDownload cancelled.")
        return True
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

    selected_group: FormatGroup | None = None
    selected_quality: QualityOption | None = None
    filename_stem = ""

    try:
        while True:
            # Step 1: Display and choose format
            if selected_group is None:
                print("\nAvailable Formats:")
                for idx, group in enumerate(groups, start=1):
                    print(f"  {idx}. {group.ext:<5} ({group.kind:<13}) - {group.summary}")

                format_idx = prompt_choice(
                    f"\nSelect a format (1-{len(groups)}, or 'c' to cancel): ",
                    len(groups),
                    allow_cancel=True,
                )
                selected_group = groups[format_idx]

            # Step 2: Display and choose quality (lowest -> highest)
            if selected_quality is None:
                print(
                    f"\nAvailable Qualities for {selected_group.ext.upper()} "
                    f"({selected_group.kind}) [lowest -> highest]:"
                )
                for idx, q in enumerate(selected_group.qualities, start=1):
                    print(f"  {idx}. {q.label:<10} ({q.details})")

                try:
                    quality_idx = prompt_choice(
                        f"\nSelect a quality (1-{len(selected_group.qualities)}, "
                        "'b' to go back, or 'c' to cancel): ",
                        len(selected_group.qualities),
                        allow_cancel=True,
                        allow_back=True,
                    )
                except StepBack:
                    selected_group = None
                    continue
                selected_quality = selected_group.qualities[quality_idx]

            # Step 3: Ask for the file name
            try:
                filename_stem = prompt_filename(
                    title,
                    selected_quality.output_ext,
                    allow_cancel=True,
                    allow_back=True,
                )
            except StepBack:
                selected_quality = None
                continue

            break
    except (DownloadCancelled, KeyboardInterrupt):
        print("\nDownload cancelled.")
        return True

    # Step 4: Download to "Saved Videos"
    try:
        if selected_quality.is_mp3 or "+" in selected_quality.format_spec:
            print("Note: Video/audio merging or MP3 conversion will run automatically after download.")
        saved_path = download_selection(
            url, selected_quality, filename_stem, ffmpeg_path, js_runtimes=js_runtimes
        )
        print(f"\nSaved successfully to:\n  {saved_path}")
    except DownloadCancelled as exc:
        if exc.cleaned_files:
            print("\n\nDownload cancelled. Partial files cleaned up.")
        else:
            print("\n\nDownload cancelled.")
    except KeyboardInterrupt:
        print("\n\nDownload cancelled.")
    except Exception as exc:
        print(f"\nDownload failed: {exc}")

    return True


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    print("=" * 50)
    print("         YouTube Terminal Downloader")
    print("=" * 50)

    try:
        check_dependencies(REQUIREMENTS_FILE, interactive=True)
    except KeyboardInterrupt:
        print("\n\nCancelled. Goodbye!")
        return

    if _import_yt_dlp() is None:
        print("Error: 'yt-dlp' is not installed.")
        print("Install dependencies with: pip install -r requirements.txt")
        sys.exit(1)

    SAVE_DIR.mkdir(parents=True, exist_ok=True)
    ffmpeg_path = find_ffmpeg()
    js_runtimes = find_js_runtimes()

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
        except (KeyboardInterrupt, EOFError):
            print("\n\nCancelled. Goodbye!")
            break


if __name__ == "__main__":
    main()
