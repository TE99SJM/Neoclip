"""Structured, bounded diagnostic events shared by every NeoClip subsystem.

Each event is written once to stdout (``docker logs``) and kept in a small
in-memory ring so a browser can correlate its own playback trace with backend
proxy, render and storage activity. Nothing is persisted and nothing polls
unless work is active.
"""

import asyncio
import errno
import logging
import os
import shutil
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import PurePosixPath

log = logging.getLogger("neoclip.diag")
if not log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(message)s"))
    log.addHandler(_handler)
    log.setLevel(logging.INFO)
    log.propagate = False

STARTED = time.monotonic()
COALESCE_SECONDS = 10.0
STORAGE_ERRNOS = {
    errno.EIO, errno.ESTALE, errno.EHOSTDOWN, errno.EHOSTUNREACH, errno.ENETDOWN,
    errno.ENETUNREACH, errno.ECONNRESET, errno.ETIMEDOUT, errno.EAGAIN, errno.EBUSY,
    errno.ENOENT, errno.EACCES, errno.EPERM,
}


def video_label(path) -> str:
    """Readable short name for a media path (file name only)."""
    if not path:
        return "-"
    return PurePosixPath(str(path)).name or str(path)


def _value(value):
    if isinstance(value, float):
        return f"{value:.3f}".rstrip("0").rstrip(".") if value == value else "nan"
    return str(value).replace("\n", " ")[:300]


class DiagnosticLog:
    def __init__(self, size=1500, clock=time.time):
        self.events = deque(maxlen=size)
        self.sequence = 0
        self.clock = clock
        self._recent = {}

    def event(self, subsystem, message, *, video=None, job=None, coalesce=None,
              level=logging.INFO, **fields):
        now = self.clock()
        if coalesce is not None:
            key = (subsystem, coalesce)
            seen = self._recent.get(key)
            if seen and now - seen[0] < COALESCE_SECONDS:
                seen[1] += 1
                return None
            repeated = seen[1] if seen else 0
            self._recent[key] = [now, 0]
            if repeated:
                fields["repeated"] = repeated
            if len(self._recent) > 500:
                cutoff = now - COALESCE_SECONDS
                self._recent = {k: v for k, v in self._recent.items() if v[0] >= cutoff}
        self.sequence += 1
        clean = {k: v for k, v in fields.items() if v is not None and v != ""}
        entry = {
            "seq": self.sequence,
            "at": now,
            "time": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="milliseconds"),
            "uptime_s": round(time.monotonic() - STARTED, 3),
            "subsystem": subsystem,
            "video": video_label(video) if video else "",
            "job": str(job or "")[:40],
            "message": message,
            "fields": {k: (v if isinstance(v, (int, float, bool)) else _value(v))
                       for k, v in clean.items()},
        }
        entry["line"] = self.format(entry)
        self.events.append(entry)
        log.log(level, "%s %s", entry["time"], entry["line"])
        return entry

    @staticmethod
    def format(entry):
        name = f" {entry['video']}" if entry["video"] else ""
        job = f" job={entry['job']}" if entry["job"] else ""
        fields = "; ".join(f"{k}={_value(v)}" for k, v in entry["fields"].items())
        return (f"[{entry['subsystem']}]{name} — {entry['message']}"
                + (f"; {fields}" if fields else "") + job)

    def since(self, sequence=0, limit=300, subsystem=None):
        items = [e for e in self.events if e["seq"] > sequence
                 and (subsystem is None or e["subsystem"] == subsystem)]
        return items[-limit:]


diag = DiagnosticLog()


def storage_error(error: BaseException) -> str:
    code = getattr(error, "errno", None)
    if code in STORAGE_ERRNOS:
        return errno.errorcode.get(code, str(code))
    return type(error).__name__


class Stopwatch:
    def __init__(self):
        self.start = time.monotonic()

    @property
    def ms(self):
        return round((time.monotonic() - self.start) * 1000)


# --------------------------------------------------------------- resources
_cpu_last = None


def _cpu_percent():
    global _cpu_last
    if os.name == "nt":
        from .platform_compat import windows_cpu_times
        times = windows_cpu_times()
        if times is None:
            return None
        idle, total = times
        previous, _cpu_last = _cpu_last, (idle, total)
        if previous is None or total == previous[1]:
            return None
        return round(100 * (1 - (idle - previous[0]) / (total - previous[1])), 1)
    try:
        with open("/proc/stat") as stream:
            parts = [int(x) for x in stream.readline().split()[1:8]]
    except (OSError, ValueError):
        return None
    idle, total = parts[3] + parts[4], sum(parts)
    previous, _cpu_last = _cpu_last, (idle, total)
    if previous is None or total == previous[1]:
        return None
    return round(100 * (1 - (idle - previous[0]) / (total - previous[1])), 1)


def _memory():
    if os.name == "nt":
        from .platform_compat import windows_memory
        return windows_memory()
    result = {}
    try:
        with open("/proc/meminfo") as stream:
            info = {line.split(":")[0]: int(line.split()[1]) for line in stream if ":" in line}
        result["mem_used_mb"] = round((info["MemTotal"] - info["MemAvailable"]) / 1024)
        result["mem_total_mb"] = round(info["MemTotal"] / 1024)
    except (OSError, KeyError, ValueError, IndexError):
        pass
    try:
        with open("/proc/self/status") as stream:
            for line in stream:
                if line.startswith("VmRSS:"):
                    result["app_rss_mb"] = round(int(line.split()[1]) / 1024)
    except (OSError, ValueError):
        pass
    return result


def _ffmpeg_rss_mb():
    if os.name == "nt":
        from .platform_compat import windows_process_rss
        found = windows_process_rss("ffmpeg.exe")
        return (None, None) if found is None else (len(found), round(sum(found) / 1048576))
    total, count = 0, 0
    try:
        for entry in os.scandir("/proc"):
            if not entry.name.isdigit():
                continue
            try:
                with open(f"/proc/{entry.name}/comm") as stream:
                    if stream.read().strip() != "ffmpeg":
                        continue
                with open(f"/proc/{entry.name}/status") as stream:
                    for line in stream:
                        if line.startswith("VmRSS:"):
                            total += int(line.split()[1])
                count += 1
            except (OSError, ValueError):
                continue
    except OSError:
        return None, None
    return count, round(total / 1024)


_gpu_cache = (0.0, None)


async def _gpu():
    global _gpu_cache
    if time.monotonic() - _gpu_cache[0] < 10:
        return _gpu_cache[1]
    result = None
    if shutil.which("nvidia-smi"):
        try:
            process = await asyncio.create_subprocess_exec(
                "nvidia-smi", "--query-gpu=utilization.gpu,utilization.encoder,"
                "utilization.decoder,memory.used,memory.total",
                "--format=csv,noheader,nounits",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            try:
                out, _ = await asyncio.wait_for(process.communicate(), 3)
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
            values = [v.strip() for v in out.decode().splitlines()[0].split(",")]
            keys = ["gpu_util_pct", "nvenc_util_pct", "nvdec_util_pct",
                    "gpu_mem_used_mb", "gpu_mem_total_mb"]
            result = {k: (int(v) if v.isdigit() else v) for k, v in zip(keys, values)}
        except (OSError, IndexError, ValueError, asyncio.TimeoutError):
            result = None
    _gpu_cache = (time.monotonic(), result)
    return result


def _disk(paths):
    result = {}
    for label, path in paths.items():
        try:
            usage = shutil.disk_usage(path)
            result[f"{label}_free_gb"] = round(usage.free / 1e9, 1)
            result[f"{label}_used_pct"] = round(100 * usage.used / max(usage.total, 1), 1)
        except OSError as error:
            result[f"{label}_error"] = storage_error(error)
    return result


async def resource_sample(disk_paths=None, counts=None):
    sample = {"cpu_pct": _cpu_percent(), **_memory()}
    ffmpeg_count, ffmpeg_rss = _ffmpeg_rss_mb()
    sample.update(ffmpeg_processes=ffmpeg_count, ffmpeg_rss_mb=ffmpeg_rss)
    sample.update(_disk(disk_paths or {}))
    sample.update(counts or {})
    gpu = await _gpu()
    if gpu:
        sample.update(gpu)
    return {k: v for k, v in sample.items() if v is not None}


async def sample_while_busy(busy, disk_paths, counts, interval=30):
    """Log a [System] sample periodically, but only while work is active."""
    _cpu_percent()
    while True:
        await asyncio.sleep(interval)
        try:
            if busy():
                diag.event("System", "resource sample",
                           **await resource_sample(disk_paths, counts()))
            else:
                _cpu_percent()
        except Exception:  # noqa: BLE001 -- diagnostics must never stop the app
            log.debug("resource sample failed", exc_info=True)
