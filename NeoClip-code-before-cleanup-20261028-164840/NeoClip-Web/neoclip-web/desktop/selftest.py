"""Neoclip.exe --selftest REPORT: end-to-end check without opening a window.

Uses throwaway folders (never the user's settings) and the FFmpeg that the
app itself would use. Exercises: settings validation, hardware detection,
process suspend/resume, queue file locking, the library-scan helper process,
a 360p/600 kb/s preview (non-default quality), standard + audio-only clips,
a clip edit and an individual + highlight-reel render.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


class Report:
    def __init__(self, path):
        self.path = Path(path)
        self.lines, self.failed = [], 0

    def check(self, name, ok, detail=""):
        self.lines.append(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
        self.failed += 0 if ok else 1
        self.flush()
        return ok

    def note(self, text):
        self.lines.append(f"[INFO] {text}")
        self.flush()

    def flush(self):
        try:
            self.path.write_text("\n".join(self.lines) + "\n", encoding="utf-8")
        except OSError:
            pass


def _ff(name):
    directory = os.environ.get("NEOCLIP_FFMPEG_DIR")
    if directory:
        exe = Path(directory) / (name + (".exe" if os.name == "nt" else ""))
        if exe.is_file():
            return str(exe)
    return name


def _run(args, timeout=120):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                          creationflags=NO_WINDOW, stdin=subprocess.DEVNULL)


def _probe(path):
    out = _run([_ff("ffprobe"), "-v", "error", "-show_streams", "-show_format", "-of", "json",
                str(path)]).stdout
    return json.loads(out or "{}")


class Client:
    def __init__(self, base):
        self.base = base

    def call(self, method, path, body=None, timeout=60):
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base + path, data=data, method=method,
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as reply:
                raw = reply.read()
                kind = reply.headers.get("Content-Type", "")
                return reply.status, (json.loads(raw) if "json" in kind else raw)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode(errors="replace")


def _suspend_test(report):
    from app.platform_compat import resume_process, suspend_process
    progress = Path(tempfile.mkdtemp()) / "progress.txt"
    process = subprocess.Popen(
        [_ff("ffmpeg"), "-hide_banner", "-loglevel", "error", "-nostdin", "-re", "-f", "lavfi",
         "-i", "testsrc2=size=160x120:rate=30", "-t", "60", "-progress", str(progress),
         "-f", "null", "-"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=NO_WINDOW)

    def frames():
        try:
            values = [int(line.split("=")[1]) for line in progress.read_text().splitlines()
                      if line.startswith("frame=")]
            return values[-1] if values else 0
        except (OSError, ValueError):
            return 0
    try:
        time.sleep(2.5)
        suspend_process(process.pid)
        time.sleep(0.8)
        frozen_at = frames()
        time.sleep(2.0)
        still = frames()
        resume_process(process.pid)
        time.sleep(2.5)
        after = frames()
        report.check("Background encoder pause/resume (process suspend)",
                     frozen_at > 0 and still == frozen_at and after > still,
                     f"frames before={frozen_at} while paused={still} after resume={after}")
    finally:
        process.kill()
        process.wait()


def _lock_test(report):
    from app.platform_compat import lock_file, unlock_file
    path = Path(tempfile.mkdtemp()) / "q.lock"
    first, second = open(path, "a+"), open(path, "a+")
    try:
        lock_file(first, blocking=False)
        try:
            lock_file(second, blocking=False)
            blocked = False
        except BlockingIOError:
            blocked = True
        unlock_file(first)
        lock_file(second, blocking=False)
        report.check("Queue/render file locking", blocked, "second lock refused while held")
    finally:
        first.close()
        second.close()


def _settings_tests(report, root):
    from desktop import settings as config
    videos, clips = root / "videos", root / "clips"
    videos.mkdir(parents=True, exist_ok=True)
    base = dict(config.defaults(), input_folder=str(videos), output_folder=str(clips),
                data_folder=str(root / "data"))
    ok = config.validate(base, create=True)
    report.check("Settings: valid folders accepted", ok["ok"], json.dumps(ok["errors"]))
    inside = config.validate(dict(base, output_folder=str(videos / "out")))
    report.check("Settings: output inside video folder rejected", "output_folder" in inside["errors"])
    missing = config.validate(dict(base, input_folder=str(root / "nope")))
    report.check("Settings: missing video folder rejected", "input_folder" in missing["errors"])
    bad = config.validate(dict(base, proxy_height=999, proxy_video_kbps=5))
    report.check("Settings: invalid preview quality rejected",
                 "proxy_height" in bad["errors"] and "proxy_video_kbps" in bad["errors"])
    env = config.backend_env(dict(base, proxy_height=480, hardware="cpu"), None)
    report.check("Settings: preview quality and CPU-only mapped to the engine",
                 env["NEOCLIP_PROXY_HEIGHT"] == "480" and env["NEOCLIP_PROXY_VIDEO_KBPS"] == "2500"
                 and env["NEOCLIP_PIPELINES"] == "cpu")


def _wait(predicate, timeout, interval=0.5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    return None


def run(report_path: str) -> int:
    report = Report(report_path)
    root = Path(tempfile.mkdtemp(prefix="neoclip-selftest-"))
    os.environ["NEOCLIP_HOME"] = str(root / "home")
    report.note(f"Python {sys.version.split()[0]} on {sys.platform}; frozen={getattr(sys, 'frozen', False)}")
    backend = None
    try:
        from desktop import launcher
        from desktop import settings as config
        videos, clips = root / "videos", root / "clips"
        (videos / "Week 1").mkdir(parents=True)
        settings = dict(config.defaults(), input_folder=str(videos), output_folder=str(clips),
                        data_folder=str(root / "data"), proxy_height=360, proxy_video_kbps=600,
                        cpu_threads=2)
        started = launcher.prepare_environment(settings)
        report.note(f"FFmpeg folder: {started['ffmpeg_dir']}")
        hw = started["hardware"]
        report.check("FFmpeg found", bool(hw.get("ffmpeg")), hw.get("version", ""))
        for vendor in ("nvidia", "intel", "amd"):
            item = hw.get(vendor, {})
            report.note(f"Hardware {item.get('label', vendor)}: "
                        f"{'working' if item.get('available') else item.get('detail', 'n/a')}")
        report.note("Encoder ladder: " + os.environ["NEOCLIP_PIPELINES"])

        _settings_tests(report, root / "settings-check")
        _lock_test(report)
        _suspend_test(report)

        source = videos / "Week 1" / "Game film.mp4"
        made = _run([_ff("ffmpeg"), "-v", "error", "-y", "-f", "lavfi", "-i",
                     "testsrc2=size=1280x720:rate=30:duration=24", "-f", "lavfi", "-i",
                     "sine=frequency=440:sample_rate=48000:duration=24", "-c:v", "libx264",
                     "-preset", "ultrafast", "-g", "30", "-c:a", "aac", "-shortest", str(source)])
        report.check("Test video created", made.returncode == 0 and source.is_file(), made.stderr[-300:])

        backend = launcher.Backend()
        backend.start()
        report.check("Engine started on 127.0.0.1", True, backend.url)
        api = Client(backend.url)

        code, info = api.call("GET", "/api/desktop/info")
        report.check("Desktop info reports chosen folders and quality",
                     code == 200 and info["desktop"] and info["proxy_height"] == 360
                     and info["proxy_video_kbps"] == 600 and Path(info["input_folder"]) == videos.resolve(),
                     json.dumps(info)[:400])

        def listed():
            status, body = api.call("GET", "/api/files?details=true")
            files = body.get("files", []) if status == 200 and isinstance(body, dict) else []
            return next((f for f in files if f["path"] == "Week 1/Game film.mp4"), None)
        entry = _wait(listed, 60)
        report.check("Library scan helper found the video in a subfolder", bool(entry),
                     json.dumps(entry)[:200] if entry else "not listed")
        if not entry:
            return 1
        path = entry["path"]

        code, selected = api.call("POST", "/api/source", {"path": path, "current_time": 0}, 120)
        report.check("Video selected; preview job started", code == 200, str(selected)[:300])
        proxy = selected.get("proxy", {}) if isinstance(selected, dict) else {}
        job_id = proxy.get("id")
        report.note(f"Preview pipeline: {proxy.get('pipeline')}")

        def complete():
            status, body = api.call("GET", f"/api/vod/status?id={job_id}")
            return body if status == 200 and body.get("build_status") == "complete" else None
        done = _wait(complete, 240, 1)
        report.check("Full preview built", bool(done), (done or {}).get("message", "timed out"))
        if done:
            data_root = Path(os.environ["DATA_ROOT"])
            segments = sorted((data_root / "proxies").rglob("segment_*.ts"))
            height = None
            if segments:
                streams = _probe(segments[0]).get("streams", [])
                height = next((s.get("height") for s in streams if s.get("codec_type") == "video"), None)
            report.check("Preview uses the chosen 360p quality", height == 360,
                         f"segment height={height}, cache={info.get('proxy_cache')}")
            status, playlist = api.call(
                "GET", f"/api/vod/playlist.m3u8?id={job_id}&generation={done.get('generation')}")
            report.check("Preview playlist served", status == 200 and b"#EXTM3U" in (playlist or b""))

        code, body = api.call("POST", "/api/clips", {"path": path, "name": "Touchdown",
                                                     "start_s": 2, "end_s": 6})
        report.check("Clip added", code == 200, str(body)[:200])
        code, body = api.call("POST", "/api/clips", {"path": path, "name": "Play call audio",
                                                     "start_s": 8, "end_s": 11, "audio_only": True})
        report.check("Audio-only clip added", code == 200, str(body)[:200])
        clip_list = body.get("clips", []) if isinstance(body, dict) else []
        if clip_list:
            first = clip_list[0]
            code, edited = api.call("PATCH", f"/api/clips/{first['id']}",
                                    {"path": path, "name": "Touchdown run", "start_s": 2,
                                     "end_s": 7, "audio_only": False})
            report.check("Queued clip edited", code == 200, str(edited)[:200])

        code, body = api.call("POST", "/api/render", {"path": path, "mode": "both",
                                                      "prefix": "selftest"})
        report.check("Render started", code == 200, str(body)[:200])

        def rendered():
            status, body = api.call("GET", "/api/render/status")
            if status == 200 and not body.get("active") and not body.get("queued") and \
                    body.get("status") in {"done", "error", "cancelled"}:
                return body
            return None
        final = _wait(rendered, 300, 1)
        report.check("Render finished", bool(final) and final.get("status") == "done",
                     json.dumps(final)[:400] if final else "timed out")
        if final:
            report.check("Source renamed to \"… clipped\" after the render",
                         str(final.get("renamed_to", "")).endswith("Game film clipped.mp4")
                         and not final.get("rename_warning")
                         and (videos / "Week 1" / "Game film clipped.mp4").is_file(),
                         final.get("rename_warning") or final.get("renamed_to", ""))
        code, resources = api.call("GET", "/api/diagnostics/resources")
        report.check("Resource diagnostics (memory, CPU, FFmpeg processes)",
                     code == 200 and resources.get("mem_total_mb", 0) > 0
                     and "app_rss_mb" in resources and "ffmpeg_processes" in resources,
                     json.dumps(resources)[:300] if isinstance(resources, dict) else str(resources))
        outputs = sorted(clips.rglob("*.mp4"))
        report.note("Outputs: " + ", ".join(str(p.relative_to(clips)) for p in outputs))
        report.check("Three MP4 files written (2 clips + highlight reel)", len(outputs) == 3)
        for output in outputs:
            meta = _probe(output)
            kinds = sorted(s.get("codec_type") for s in meta.get("streams", []))
            report.check(f"Playable output: {output.name}", kinds == ["audio", "video"],
                         f"{float(meta.get('format', {}).get('duration', 0)):.1f}s {kinds}")
        audio_only = [p for p in outputs if "audio" in p.name.lower()]
        if audio_only:
            stream = next(s for s in _probe(audio_only[0])["streams"] if s["codec_type"] == "video")
            report.check("Audio-only clip uses the configured 1280x720 picture",
                         (stream["width"], stream["height"]) == (1280, 720))
        return 0 if report.failed == 0 else 1
    except Exception:
        report.check("Self-test crashed", False, traceback.format_exc()[-1500:])
        return 1
    finally:
        if backend:
            backend.stop()
        report.note(f"Finished with {report.failed} failure(s)")
