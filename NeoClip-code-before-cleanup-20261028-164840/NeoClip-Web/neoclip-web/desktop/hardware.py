"""Find which hardware video encoders actually work on this PC.

Each vendor is tested with a tiny synthetic encode, so a driver that is
missing or too old is reported as unavailable instead of failing a render.
Results are cached per FFmpeg build; Settings can re-run detection.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

TESTS = {
    "nvidia": ("h264_nvenc", "NVIDIA NVENC"),
    "intel": ("h264_qsv", "Intel Quick Sync"),
    "amd": ("h264_amf", "AMD AMF"),
}
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def ffmpeg_path(name: str = "ffmpeg") -> str | None:
    directory = os.getenv("NEOCLIP_FFMPEG_DIR")
    if directory:
        exe = Path(directory) / (name + (".exe" if os.name == "nt" else ""))
        if exe.is_file():
            return str(exe)
    return shutil.which(name)


def _run(args: list[str], timeout: float = 15) -> tuple[int, str]:
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                              creationflags=NO_WINDOW, stdin=subprocess.DEVNULL)
        return done.returncode, (done.stderr or "") + (done.stdout or "")
    except subprocess.TimeoutExpired:
        return -1, "timed out"
    except OSError as exc:
        return -1, str(exc)


def ffmpeg_version(ffmpeg: str) -> str:
    code, out = _run([ffmpeg, "-hide_banner", "-version"], 10)
    return out.splitlines()[0].strip() if code == 0 and out else ""


def _test(ffmpeg: str, encoder: str) -> tuple[bool, str]:
    code, out = _run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
        "-f", "lavfi", "-i", "color=c=black:s=320x240:r=30",
        "-frames:v", "10", "-pix_fmt", "nv12" if encoder == "h264_qsv" else "yuv420p",
        "-c:v", encoder, "-f", "null", "-",
    ], 20)
    lines = [line for line in out.strip().splitlines() if line.strip()]
    useful = [line for line in lines if "Nothing was written" not in line
              and "Conversion failed" not in line and "Error while" not in line]
    detail = re.sub(r"^\[[^\]]*@ (?:0x)?[0-9a-fA-F]+\]\s*", "", (useful or lines or [""])[0].strip())
    return code == 0, ("No compatible device or driver found — " + detail)[:300] if detail else ""


def detect(ffmpeg: str | None = None) -> dict:
    ffmpeg = ffmpeg or ffmpeg_path()
    result = {"ffmpeg": ffmpeg or "", "checked_at": time.time(), "version": ""}
    if not ffmpeg:
        for vendor, (_, label) in TESTS.items():
            result[vendor] = {"label": label, "available": False, "detail": "FFmpeg not found"}
        return result
    result["version"] = ffmpeg_version(ffmpeg)
    code, encoders = _run([ffmpeg, "-hide_banner", "-encoders"], 15)

    def check(item):
        vendor, (encoder, label) = item
        if code != 0 or encoder not in encoders:
            return vendor, {"label": label, "available": False,
                            "detail": "Not included in this FFmpeg build"}
        ok, detail = _test(ffmpeg, encoder)
        return vendor, {"label": label, "available": ok,
                        "detail": "Working" if ok else (detail or "Encoder test failed")}

    with ThreadPoolExecutor(max_workers=3) as pool:
        for vendor, info in pool.map(check, TESTS.items()):
            result[vendor] = info
    return result


def _signature(ffmpeg: str | None) -> str:
    if not ffmpeg:
        return ""
    try:
        stat = Path(ffmpeg).stat()
        return f"{Path(ffmpeg).resolve()}|{stat.st_size}|{int(stat.st_mtime)}"
    except OSError:
        return ffmpeg


def cached(cache_file: Path, refresh: bool = False) -> dict:
    ffmpeg = ffmpeg_path()
    signature = _signature(ffmpeg)
    if not refresh:
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            if data.get("signature") == signature:
                return data
        except (OSError, ValueError):
            pass
    data = detect(ffmpeg)
    data["signature"] = signature
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError:
        pass
    return data
