"""Neoclip.exe settings: defaults, validation, persistence and backend env.

Settings live in %LOCALAPPDATA%\\NeoClip\\settings.json (one JSON object).
They are applied when the app starts, so "Save & restart" relaunches it.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

SETTINGS_VERSION = 1

HARDWARE_CHOICES = {
    "auto": "Automatic (best detected)",
    "nvidia": "NVIDIA (NVENC/CUDA)",
    "intel": "Intel Quick Sync",
    "amd": "AMD AMF",
    "cpu": "CPU only",
}
PROXY_HEIGHTS = (240, 360, 480, 720, 1080)
DEFAULT_PROXY_KBPS = {240: 1000, 360: 1500, 480: 2500, 720: 4000, 1080: 8000}
PROXY_AUDIO_CHOICES = (64, 96, 128, 160, 192)
AUDIO_ONLY_SIZES = ("640x360", "1280x720", "1920x1080")
PAUSE_MODES = ("suspend", "restart")
VENDOR_PIPELINES = {
    "nvidia": ["cuda", "upload", "nvenc"],
    "intel": ["qsv"],
    "amd": ["amf"],
    "cpu": [],
}


def app_home() -> Path:
    base = os.getenv("LOCALAPPDATA") if os.name == "nt" else os.getenv("XDG_DATA_HOME")
    root = Path(base) if base else Path.home() / ".local" / "share"
    override = os.getenv("NEOCLIP_HOME")
    return Path(override) if override else root / "NeoClip"


def settings_path() -> Path:
    return app_home() / "settings.json"


def _cpu_default() -> int:
    count = os.cpu_count() or 2
    return max(2, min(8, count // 2))


def defaults() -> dict:
    home = Path.home()
    videos = home / "Videos"
    return {
        "version": SETTINGS_VERSION,
        "input_folder": str(videos if videos.is_dir() else home),
        "output_folder": str(home / "NeoClip Clips"),
        "data_folder": str(app_home() / "data"),
        "hardware": "auto",
        "cpu_threads": _cpu_default(),
        "proxy_height": 240,
        "proxy_video_kbps": 0,          # 0 = recommended for the chosen size
        "proxy_audio_kbps": 96,
        "proxy_retention_days": 14,
        "pause_mode": "suspend",
        "audio_only_size": "1280x720",
        "ffmpeg_folder": "",            # blank = FFmpeg bundled in Neoclip.exe
        "allow_delete": True,
        "start_maximized": False,
        "clear_previews_on_restart": False,
    }


def _as_int(value, fallback):
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def normalize(raw: dict | None) -> dict:
    """Fill gaps and coerce types; unknown keys are dropped."""
    result = defaults()
    if not isinstance(raw, dict):
        return result
    for key, default in result.items():
        if key not in raw or key == "version":
            continue
        value = raw[key]
        if isinstance(default, bool):
            result[key] = bool(value)
        elif isinstance(default, int):
            result[key] = _as_int(value, default)
        else:
            result[key] = str(value if value is not None else "").strip()
    return result


def load() -> tuple[dict, bool]:
    """(settings, first_run). A corrupt file is kept aside, not overwritten."""
    path = settings_path()
    try:
        return normalize(json.loads(path.read_text(encoding="utf-8"))), False
    except FileNotFoundError:
        return defaults(), True
    except (OSError, ValueError):
        try:
            path.replace(path.with_suffix(".corrupt.json"))
        except OSError:
            pass
        return defaults(), True


def save(settings: dict) -> None:
    path = settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = normalize(settings)
    fd, temp = tempfile.mkstemp(prefix=".settings-", suffix=".json", dir=path.parent)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2)
    os.replace(temp, path)


def _same_or_inside(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _resolved(text: str) -> Path:
    return Path(os.path.expandvars(text)).expanduser().resolve()


def _writable(folder: Path) -> str:
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return f"Cannot create this folder ({exc.strerror or exc})."
    try:
        fd, probe = tempfile.mkstemp(prefix=".neoclip-write-test-", dir=folder)
        os.close(fd)
        os.unlink(probe)
    except OSError as exc:
        return f"NeoClip cannot write here ({exc.strerror or exc})."
    return ""


def validate(raw: dict, create: bool = False) -> dict:
    """Return {"ok", "errors": {field: msg}, "warnings": [...], "settings"}.

    create=True also creates missing output/data folders (used on save).
    """
    s = normalize(raw)
    errors, warnings = {}, []

    folder_paths = {}
    for key, label in (("input_folder", "Video folder"),
                       ("output_folder", "Output folder"),
                       ("data_folder", "App data folder")):
        if not s[key]:
            errors[key] = f"Choose a {label.lower()}."
            continue
        try:
            folder_paths[key] = _resolved(s[key])
            s[key] = str(folder_paths[key])
        except (OSError, RuntimeError, ValueError):
            errors[key] = "This is not a valid folder path."

    source = folder_paths.get("input_folder")
    if source is not None and "input_folder" not in errors:
        if not source.is_dir():
            errors["input_folder"] = "This folder does not exist or is not reachable (check the drive or NAS)."
        else:
            try:
                next(os.scandir(source), None)
            except OSError as exc:
                errors["input_folder"] = f"NeoClip cannot read this folder ({exc.strerror or exc})."

    for key in ("output_folder", "data_folder"):
        folder = folder_paths.get(key)
        if folder is None or key in errors:
            continue
        if source is not None and (_same_or_inside(folder, source)):
            errors[key] = ("Must not be the video folder or inside it — NeoClip would list "
                           "its own files as source videos.")
            continue
        if source is not None and key == "output_folder" and _same_or_inside(source, folder):
            errors[key] = "Must not contain the video folder."
            continue
        if create:
            problem = _writable(folder)
            if problem:
                errors[key] = problem
        elif folder.exists() and not folder.is_dir():
            errors[key] = "A file with this name already exists."
        elif not folder.exists():
            warnings.append(f"{folder} will be created when you save.")

    if s["hardware"] not in HARDWARE_CHOICES:
        errors["hardware"] = "Choose a hardware option."
    cpus = os.cpu_count() or 2
    if not 1 <= s["cpu_threads"] <= max(1, cpus):
        errors["cpu_threads"] = f"Enter 1 to {cpus} (this PC has {cpus} logical processors)."
    if s["proxy_height"] not in PROXY_HEIGHTS:
        errors["proxy_height"] = "Choose a preview size."
    if s["proxy_video_kbps"] != 0 and not 200 <= s["proxy_video_kbps"] <= 20000:
        errors["proxy_video_kbps"] = "Enter 200–20000 kb/s, or 0 for the recommended rate."
    if s["proxy_audio_kbps"] not in PROXY_AUDIO_CHOICES:
        errors["proxy_audio_kbps"] = "Choose a preview audio bit rate."
    if not 1 <= s["proxy_retention_days"] <= 365:
        errors["proxy_retention_days"] = "Enter 1 to 365 days."
    if s["pause_mode"] not in PAUSE_MODES:
        errors["pause_mode"] = "Choose a pause method."
    if s["audio_only_size"] not in AUDIO_ONLY_SIZES:
        errors["audio_only_size"] = "Choose a picture size."
    if s["ffmpeg_folder"]:
        folder = Path(os.path.expandvars(s["ffmpeg_folder"])).expanduser()
        exe = ".exe" if os.name == "nt" else ""
        missing = [n for n in ("ffmpeg", "ffprobe") if not (folder / (n + exe)).is_file()]
        if missing:
            errors["ffmpeg_folder"] = "This folder needs " + " and ".join(n + exe for n in missing) + "."
        else:
            s["ffmpeg_folder"] = str(folder.resolve())

    if s["proxy_height"] >= 720:
        warnings.append("720p/1080p previews take longer to build and use more disk space.")
    return {"ok": not errors, "errors": errors, "warnings": warnings, "settings": s}


def proxy_video_kbps(s: dict) -> int:
    return s["proxy_video_kbps"] or DEFAULT_PROXY_KBPS.get(s["proxy_height"], 1000)


def pipelines(s: dict, detected: dict | None) -> list[str]:
    """Encoder ladder for NEOCLIP_PIPELINES (CPU is always appended by the app)."""
    choice = s["hardware"]
    if choice != "auto":
        return VENDOR_PIPELINES.get(choice, [])
    if not detected:
        return ["cuda", "upload", "nvenc", "qsv", "amf"]
    names = []
    for vendor in ("nvidia", "intel", "amd"):
        if detected.get(vendor, {}).get("available"):
            names += VENDOR_PIPELINES[vendor]
    return names


def backend_env(s: dict, detected: dict | None) -> dict:
    """Environment variables the NeoClip backend reads at import time."""
    data = Path(s["data_folder"])
    return {
        "MEDIA_ROOT": s["input_folder"],
        "EXPORT_ROOT": s["output_folder"],
        "DATA_ROOT": str(data),
        "NEOCLIP_QUEUE_FILE": str(data / "neoclip_queue.json"),
        "FFMPEG_CPU_THREADS": str(s["cpu_threads"]),
        "NEOCLIP_PIPELINES": ",".join(pipelines(s, detected)) or "cpu",
        "NEOCLIP_PROXY_HEIGHT": str(s["proxy_height"]),
        "NEOCLIP_PROXY_VIDEO_KBPS": str(proxy_video_kbps(s)),
        "NEOCLIP_PROXY_AUDIO_KBPS": str(s["proxy_audio_kbps"]),
        "NEOCLIP_PROXY_RETENTION_DAYS": str(s["proxy_retention_days"]),
        "NEOCLIP_PROXY_PAUSE_MODE": s["pause_mode"],
        "NEOCLIP_AUDIO_ONLY_SIZE": s["audio_only_size"],
        "NEOCLIP_ALLOW_DELETE": "1" if s["allow_delete"] else "0",
        "NEOCLIP_DESKTOP": "1",
        "REQUIRE_FULL_GPU": "0",
    }
