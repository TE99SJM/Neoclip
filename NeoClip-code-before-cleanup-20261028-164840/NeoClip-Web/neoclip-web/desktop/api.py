"""JavaScript bridge for the Settings tab (window.pywebview.api.*).

Every public method is callable from the page and returns JSON-friendly data.
Folder pickers are native Windows dialogs; saving relaunches NeoClip so the
backend starts cleanly with the new folders and preview/hardware options.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

from desktop import hardware
from desktop import settings as config

log = logging.getLogger("neoclip.desktop.api")


def _folder_size(path: Path, limit_seconds: float = 3.0) -> int:
    total, deadline = 0, time.monotonic() + limit_seconds
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
        if time.monotonic() > deadline:
            break
    return total


class DesktopApi:
    def __init__(self, settings, first_run, started, log_file, backend, selftest_report=None):
        self._settings = settings
        self._first_run = first_run
        self._started = started
        self._log_file = Path(log_file)
        self._backend = backend
        self._selftest_report = selftest_report
        self._lock = threading.Lock()
        self._window = None
        self.restart_requested = False
        self.selftest_passed = False

    # -------------------------------------------------------------- reading
    def _running_facts(self):
        try:
            with urllib.request.urlopen(self._backend.url + "/api/desktop/info", timeout=3) as r:
                return json.loads(r.read().decode("utf-8"))
        except (OSError, ValueError):
            return {}

    def load(self):
        """Everything the Settings tab shows."""
        current, _ = config.load()
        if self._first_run:
            current = self._settings
        detected = self._started.get("hardware") or {}
        ffmpeg = hardware.ffmpeg_path()
        return {
            "settings": current,
            "defaults": config.defaults(),
            "first_run": self._first_run,
            "validation": config.validate(current),
            "hardware": detected,
            "running": self._running_facts(),
            "choices": {
                "hardware": config.HARDWARE_CHOICES,
                "proxy_heights": list(config.PROXY_HEIGHTS),
                "proxy_kbps": config.DEFAULT_PROXY_KBPS,
                "proxy_audio": list(config.PROXY_AUDIO_CHOICES),
                "audio_only_sizes": list(config.AUDIO_ONLY_SIZES),
                "pause_modes": list(config.PAUSE_MODES),
                "cpu_count": os.cpu_count() or 2,
            },
            "paths": {
                "settings_file": str(config.settings_path()),
                "log_file": str(self._log_file),
                "ffmpeg": ffmpeg or "",
                "ffmpeg_version": detected.get("version", ""),
                "ffmpeg_bundled": bool(self._started.get("ffmpeg_dir"))
                and not self._settings.get("ffmpeg_folder"),
            },
            "build_label": os.getenv("NEOCLIP_BUILD_LABEL", ""),
        }

    def validate(self, values):
        return config.validate(values)

    def defaults(self):
        return config.defaults()

    # -------------------------------------------------------------- dialogs
    def choose_folder(self, current=""):
        if self._window is None:
            return None
        import webview
        kind = getattr(getattr(webview, "FileDialog", None), "FOLDER", None)
        if kind is None:
            kind = getattr(webview, "FOLDER_DIALOG")
        start = current if current and Path(current).is_dir() else str(Path.home())
        picked = self._window.create_file_dialog(kind, directory=start)
        if not picked:
            return None
        return str(picked[0] if isinstance(picked, (list, tuple)) else picked)

    def open_path(self, path):
        target = Path(path or "")
        if not target.exists():
            return {"ok": False, "error": f"{target} does not exist yet."}
        try:
            if os.name == "nt":
                os.startfile(str(target))  # noqa: S606 - opens Explorer
            else:
                subprocess.Popen(["xdg-open", str(target)])
            return {"ok": True}
        except OSError as exc:
            return {"ok": False, "error": str(exc)}

    def open_logs(self):
        return self.open_path(str(self._log_file.parent))

    # ------------------------------------------------------------- hardware
    def detect_hardware(self, ffmpeg_folder=""):
        """Re-test encoders (optionally with a different FFmpeg folder)."""
        if ffmpeg_folder:
            exe = Path(ffmpeg_folder) / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
            if not exe.is_file():
                return {"error": f"{exe} was not found."}
            return hardware.detect(str(exe))
        data = Path(os.environ.get("DATA_ROOT", config.defaults()["data_folder"]))
        result = hardware.cached(data / "hardware.json", refresh=True)
        self._started["hardware"] = result
        return result

    # ---------------------------------------------------------------- cache
    def preview_cache(self):
        data = Path(os.environ.get("DATA_ROOT", ""))
        current = self._running_facts().get("proxy_cache", "")
        root = data / "proxies"
        folders = []
        if root.is_dir():
            for child in sorted(root.iterdir()):
                if child.is_dir():
                    folders.append({"name": child.name, "bytes": _folder_size(child),
                                    "current": child.name == current})
        return {"root": str(root), "folders": folders}

    def clear_unused_previews(self):
        info = self.preview_cache()
        removed, freed = [], 0
        for folder in info["folders"]:
            if folder["current"]:
                continue
            shutil.rmtree(Path(info["root"]) / folder["name"], ignore_errors=True)
            removed.append(folder["name"])
            freed += folder["bytes"]
        return {"removed": removed, "freed_bytes": freed}

    # ----------------------------------------------------------------- save
    def save(self, values, restart=True):
        with self._lock:
            result = config.validate(values, create=True)
            if not result["ok"]:
                return result
            config.save(result["settings"])
            log.info("Settings saved; restart=%s", restart)
            if restart:
                self.restart_requested = True
                threading.Timer(0.4, self._close_window).start()
            return dict(result, saved=True, restarting=bool(restart))

    def _close_window(self):
        try:
            if self._window is not None:
                self._window.destroy()
        except Exception:
            log.exception("Could not close the window for restart")

    def render_active(self):
        try:
            with urllib.request.urlopen(self._backend.url + "/api/render/status", timeout=2) as r:
                status = json.loads(r.read().decode("utf-8"))
            return bool(status.get("active") or status.get("queued"))
        except (OSError, ValueError):
            return False

    def on_closing(self):
        """Ask before closing while clips are rendering (returning False keeps it open)."""
        if self.restart_requested or self._selftest_report:
            return True
        if not self.render_active():
            return True
        try:
            return bool(self._window.create_confirmation_dialog(
                "NeoClip is rendering",
                "Clips are still rendering. Closing NeoClip stops the render. Close anyway?"))
        except Exception:
            return True

    # ------------------------------------------------------------- selftest
    def report_selftest(self, result):
        """Called by desktop-settings.js when started with ?selftest=1."""
        ok = bool(isinstance(result, dict) and result.get("ok"))
        self.selftest_passed = ok
        if self._selftest_report:
            Path(self._selftest_report).write_text(
                json.dumps({"passed": ok, "page": result}, indent=2), encoding="utf-8")
        threading.Timer(0.5, self._close_window).start()
        return {"received": True}

    def selftest_timeout(self):
        if not self.selftest_passed and self._selftest_report:
            if not Path(self._selftest_report).exists():
                Path(self._selftest_report).write_text(
                    json.dumps({"passed": False, "error": "page never reported"}), encoding="utf-8")
            self._close_window()

