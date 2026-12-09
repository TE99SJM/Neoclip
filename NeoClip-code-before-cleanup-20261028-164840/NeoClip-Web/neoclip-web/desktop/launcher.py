"""Neoclip.exe — NeoClip V2.2.1 as a Windows desktop application.

The unchanged V2.2.1 FastAPI backend runs on 127.0.0.1 inside this process
and the editor opens in a native WebView2 window. Folders, preview quality,
hardware and other options come from the Settings tab and are applied when
the app (re)starts.

Command-line switches (used by the build and for troubleshooting):
  --selftest REPORT       headless end-to-end check (no window), exit code 0/1
  --gui-selftest REPORT   open the window, check the Settings tab, then exit
  --neoclip-helper NAME   internal: run a helper module (library scanner)
"""
from __future__ import annotations

import asyncio
import logging
import logging.handlers
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from desktop import settings as config  # noqa: E402

BUILD_LABEL = "2.2.1-win.1"
PREFERRED_PORT = 38821
log = logging.getLogger("neoclip.desktop")
ORIGINAL_PATH = os.environ.get("PATH", "")
BACKEND_KEYS = (
    "MEDIA_ROOT", "EXPORT_ROOT", "DATA_ROOT", "NEOCLIP_QUEUE_FILE", "FFMPEG_CPU_THREADS",
    "NEOCLIP_PIPELINES", "NEOCLIP_PROXY_HEIGHT", "NEOCLIP_PROXY_VIDEO_KBPS",
    "NEOCLIP_PROXY_AUDIO_KBPS", "NEOCLIP_PROXY_RETENTION_DAYS", "NEOCLIP_PROXY_PAUSE_MODE",
    "NEOCLIP_AUDIO_ONLY_SIZE", "NEOCLIP_ALLOW_DELETE", "NEOCLIP_DESKTOP",
    "NEOCLIP_FFMPEG_DIR", "NEOCLIP_BUILD_LABEL", "REQUIRE_FULL_GPU",
)


# --------------------------------------------------------------------- utils
def resource_root() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))


def bundled_ffmpeg_dir() -> Path | None:
    exe = ".exe" if os.name == "nt" else ""
    for folder in (resource_root() / "ffmpeg-bin", Path(__file__).resolve().parent / "ffmpeg-bin"):
        if (folder / f"ffmpeg{exe}").is_file() and (folder / f"ffprobe{exe}").is_file():
            return folder
    return None


def message_box(text: str, title: str = "NeoClip", yes_no: bool = False) -> bool:
    log.info("Dialog: %s", text)
    if os.name == "nt":
        try:
            import ctypes
            flags = 0x04 | 0x30 if yes_no else 0x40  # MB_YESNO|ICONWARNING / ICONINFORMATION
            return ctypes.windll.user32.MessageBoxW(None, text, title, flags | 0x10000) == 6
        except Exception:
            pass
    print(f"{title}: {text}", file=sys.stderr)
    return False


def setup_logging() -> Path:
    folder = config.app_home() / "logs"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "neoclip.log"
    handler = logging.handlers.RotatingFileHandler(path, maxBytes=2_000_000, backupCount=3,
                                                   encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    # A windowed exe has no console: give print()/uvicorn somewhere to write.
    if sys.stdout is None or sys.stderr is None:
        stream = open(folder / "console.log", "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stdout or stream
        sys.stderr = sys.stderr or stream
    return path


class InstanceLock:
    """One running Neoclip.exe per Windows user (they share one clip queue)."""

    def __init__(self):
        self.stream = None

    def acquire(self, wait_seconds: float = 12) -> bool:
        from app.platform_compat import lock_file
        path = config.app_home() / "neoclip.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + wait_seconds
        while True:
            stream = open(path, "a+")
            try:
                lock_file(stream, blocking=False)
                self.stream = stream
                return True
            except (BlockingIOError, OSError):
                stream.close()
                if time.monotonic() > deadline:
                    return False
                time.sleep(0.25)

    def release(self):
        if self.stream:
            from app.platform_compat import unlock_file
            unlock_file(self.stream)
            self.stream.close()
            self.stream = None


def free_port(preferred: int = PREFERRED_PORT) -> int:
    for port in (preferred, 0):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
                return sock.getsockname()[1]
            except OSError:
                continue
    raise RuntimeError("No free local port")


# ------------------------------------------------------------------- startup
def prepare_environment(settings: dict) -> dict:
    """Apply settings to os.environ before app.main is imported."""
    from desktop import hardware

    custom = settings.get("ffmpeg_folder") or ""
    ffmpeg_dir = custom if custom and Path(custom).is_dir() else None
    if ffmpeg_dir is None:
        bundled = bundled_ffmpeg_dir()
        ffmpeg_dir = str(bundled) if bundled else None
    from app.platform_compat import configure_child_processes
    configure_child_processes(ffmpeg_dir)

    data = Path(settings["data_folder"])
    try:
        data.mkdir(parents=True, exist_ok=True)
    except OSError:
        log.warning("Data folder %s unavailable; using the default", data)
        settings = dict(settings, data_folder=config.defaults()["data_folder"])
        data = Path(settings["data_folder"])
        data.mkdir(parents=True, exist_ok=True)

    if settings.get("clear_previews_on_restart"):
        import shutil
        shutil.rmtree(data / "proxies", ignore_errors=True)
        settings = dict(settings, clear_previews_on_restart=False)
        config.save(settings)
        log.info("Preview cache cleared at startup")

    detected = hardware.cached(data / "hardware.json")
    env = config.backend_env(settings, detected)
    env["NEOCLIP_BUILD_LABEL"] = BUILD_LABEL
    os.environ.update(env)
    log.info("Starting NeoClip %s: input=%s output=%s data=%s pipelines=%s preview=%sp/%sk",
             BUILD_LABEL, env["MEDIA_ROOT"], env["EXPORT_ROOT"], env["DATA_ROOT"],
             env["NEOCLIP_PIPELINES"], env["NEOCLIP_PROXY_HEIGHT"], env["NEOCLIP_PROXY_VIDEO_KBPS"])
    return {"settings": settings, "hardware": detected, "env": env, "ffmpeg_dir": ffmpeg_dir}


class Backend:
    """uvicorn serving app.main on 127.0.0.1 in a background thread."""

    def __init__(self, port: int | None = None):
        self.port = port or free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = None
        self.thread = None
        self.error = None

    def start(self, timeout: float = 60) -> None:
        import uvicorn

        from app.main import app

        self.server = uvicorn.Server(uvicorn.Config(
            app, host="127.0.0.1", port=self.port, access_log=False, log_level="warning",
            log_config=None, lifespan="on",
        ))
        self.server.install_signal_handlers = lambda: None

        def run():
            # FFmpeg runs through asyncio subprocesses; on Windows that needs
            # the Proactor event loop (the default policy, set explicitly).
            factory = asyncio.ProactorEventLoop if os.name == "nt" else asyncio.new_event_loop
            try:
                with asyncio.Runner(loop_factory=factory) as runner:
                    runner.run(self.server.serve())
            except BaseException as exc:  # reported to the starting thread
                self.error = exc
                log.exception("Backend stopped with an error")

        self.thread = threading.Thread(target=run, name="neoclip-backend", daemon=True)
        self.thread.start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.thread.is_alive():
                raise RuntimeError(f"NeoClip's engine stopped during startup: {self.error}")
            try:
                with urllib.request.urlopen(self.url + "/api/status", timeout=2) as reply:
                    if reply.status == 200:
                        return
            except OSError:
                time.sleep(0.2)
        raise RuntimeError("NeoClip's engine did not start within a minute.")

    def stop(self, timeout: float = 20) -> None:
        if self.server:
            self.server.should_exit = True
        if self.thread:
            self.thread.join(timeout)


def relaunch() -> None:
    env = {k: v for k, v in os.environ.items() if k not in BACKEND_KEYS}
    env["PATH"] = ORIGINAL_PATH
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"  # new, independent onefile instance
    args = [sys.executable] if getattr(sys, "frozen", False) else \
        [sys.executable, str(Path(__file__).resolve())]
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(args, env=env, close_fds=True, creationflags=flags,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# ---------------------------------------------------------------------- main
def run_helper(argv: list[str]) -> int:
    name, args = argv[0], argv[1:]
    if name == "library_scan":
        from app import library_scan
        return library_scan.main(args)
    print(f"Unknown helper {name}", file=sys.stderr)
    return 2


def main(argv: list[str]) -> int:
    if argv[:1] == ["--neoclip-helper"]:
        return run_helper(argv[1:])
    if argv[:1] == ["--selftest"]:
        from desktop import selftest
        return selftest.run(argv[1] if len(argv) > 1 else "neoclip-selftest.txt")

    gui_selftest = argv[1] if argv[:1] == ["--gui-selftest"] and len(argv) > 1 else None
    if argv[:1] == ["--gui-selftest"]:
        import tempfile
        os.environ.setdefault("NEOCLIP_HOME", tempfile.mkdtemp(prefix="neoclip-gui-test-"))
    log_file = setup_logging()
    lock = InstanceLock()
    if not lock.acquire():
        message_box("NeoClip is already open. Use the window that is already running.")
        return 1
    restart = False
    backend = None
    try:
        settings, first_run = config.load()
        if gui_selftest:
            home = config.app_home()
            for sub in ("videos", "clips"):
                (home / sub).mkdir(parents=True, exist_ok=True)
            settings.update(input_folder=str(home / "videos"), output_folder=str(home / "clips"))
        started = prepare_environment(settings)
        settings = started["settings"]
        check = config.validate(settings)
        backend = Backend()
        try:
            backend.start()
        except Exception as exc:
            log.exception("Startup failed")
            if message_box(f"NeoClip could not start.\n\n{exc}\n\nReset NeoClip's folders to the "
                           f"defaults and try again?\n\nLog: {log_file}", yes_no=True):
                config.save(dict(config.defaults(), **{k: v for k, v in settings.items()
                                                       if k not in ("input_folder", "output_folder",
                                                                    "data_folder", "ffmpeg_folder")}))
                restart = True
            return 1

        from desktop.api import DesktopApi
        api = DesktopApi(settings=settings, first_run=first_run, started=started,
                         log_file=log_file, backend=backend, selftest_report=gui_selftest)
        import webview

        query = []
        if first_run or not check["ok"]:
            query.append("settings=1")
        if first_run:
            query.append("welcome=1")
        if gui_selftest:
            query.append("selftest=1")
        url = backend.url + "/" + ("?" + "&".join(query) if query else "")
        window = webview.create_window(
            f"NeoClip {BUILD_LABEL}", url, js_api=api, width=1280, height=900,
            min_size=(820, 600), resizable=True, maximized=bool(settings.get("start_maximized")),
            background_color="#111111", text_select=True,
        )
        api._window = window  # private: pywebview must not expose the native window to JS
        window.events.closing += api.on_closing
        if gui_selftest:
            threading.Timer(90, api.selftest_timeout).start()
        webview.start(private_mode=False, storage_path=str(config.app_home() / "webview"),
                      debug=False)
        restart = api.restart_requested
        if gui_selftest:
            return 0 if api.selftest_passed else 1
        return 0
    finally:
        if backend:
            backend.stop()
        lock.release()
        if restart:
            relaunch()


def entry() -> None:
    try:
        code = main(sys.argv[1:])
    except Exception as error:  # last-chance message instead of a silent exit
        logging.getLogger("neoclip.desktop").exception("Fatal error")
        message_box(f"NeoClip stopped unexpectedly:\n\n{error}")
        code = 1
    sys.exit(code)


if __name__ == "__main__":
    entry()
