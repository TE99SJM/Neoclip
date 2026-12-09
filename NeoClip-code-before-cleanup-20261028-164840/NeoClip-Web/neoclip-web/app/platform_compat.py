"""Small OS shims so the same NeoClip code runs on Linux (Docker) and Windows.

* Process pause/resume: SIGSTOP/SIGCONT on POSIX, NtSuspendProcess /
  NtResumeProcess on Windows (the same "freeze the encoder" behavior).
* File locks: fcntl.flock on POSIX, msvcrt byte-range locks on Windows.
* Child processes: on Windows, FFmpeg/ffprobe/nvidia-smi run without flashing
  console windows, and bare "ffmpeg"/"ffprobe" resolve to the configured copy.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

IS_WINDOWS = os.name == "nt"

if IS_WINDOWS:  # pragma: no cover - exercised by the Windows self-test
    import ctypes
    import msvcrt
    from ctypes import wintypes

    _PROCESS_SUSPEND_RESUME = 0x0800
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ntdll = ctypes.WinDLL("ntdll")
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _ntdll.NtSuspendProcess.argtypes = (wintypes.HANDLE,)
    _ntdll.NtResumeProcess.argtypes = (wintypes.HANDLE,)

    def _nt_call(pid: int, function) -> None:
        handle = _kernel32.OpenProcess(_PROCESS_SUSPEND_RESUME, False, int(pid))
        if not handle:
            raise ProcessLookupError(f"Process {pid} is not running")
        try:
            status = function(handle)
            if status != 0:
                raise OSError(f"Windows could not change process {pid} (NTSTATUS {status:#x})")
        finally:
            _kernel32.CloseHandle(handle)
else:
    import fcntl


def suspend_process(pid: int) -> None:
    """Freeze a running process. Raises ProcessLookupError if it has exited."""
    if IS_WINDOWS:
        _nt_call(pid, _ntdll.NtSuspendProcess)
    else:
        os.kill(pid, signal.SIGSTOP)


def resume_process(pid: int) -> None:
    """Continue a process frozen by suspend_process."""
    if IS_WINDOWS:
        _nt_call(pid, _ntdll.NtResumeProcess)
    else:
        os.kill(pid, signal.SIGCONT)


def lock_file(stream, blocking: bool = True) -> None:
    """Exclusive lock on an open file. Non-blocking failure: BlockingIOError."""
    if not IS_WINDOWS:
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        fcntl.flock(stream, flags)
        return
    stream.seek(0)
    while True:
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            if not blocking:
                raise BlockingIOError(str(exc)) from exc
            time.sleep(0.05)


def unlock_file(stream) -> None:
    if not IS_WINDOWS:
        fcntl.flock(stream, fcntl.LOCK_UN)
        return
    try:
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
    except OSError:
        pass


def frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def helper_command(module: str, *args: str) -> list[str]:
    """Command that runs a NeoClip helper module in a separate process.

    A packaged Neoclip.exe has no python.exe; it re-runs itself with a
    dispatch flag instead (the launcher handles it before starting the GUI).
    """
    if frozen():
        return [sys.executable, "--neoclip-helper", module, *args]
    from pathlib import Path
    script = Path(__file__).with_name(module + ".py")
    return [sys.executable, "-u", str(script), *args]


_TOOL_NAMES = {"ffmpeg", "ffprobe", "ffmpeg.exe", "ffprobe.exe"}
_patched = False


def configure_child_processes(ffmpeg_dir: str | None = None) -> None:
    """Windows: hide child consoles; pin bare ffmpeg/ffprobe to ffmpeg_dir.

    asyncio's Windows subprocess transport subclasses subprocess.Popen, so
    patching Popen.__init__ covers every create_subprocess_exec call.
    """
    global _patched
    if ffmpeg_dir:
        os.environ["NEOCLIP_FFMPEG_DIR"] = ffmpeg_dir
        os.environ["PATH"] = ffmpeg_dir + os.pathsep + os.environ.get("PATH", "")
    if not IS_WINDOWS or _patched:
        return
    original = subprocess.Popen.__init__
    no_window = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

    def patched(self, args, *rest, **kwargs):
        if not kwargs.get("creationflags"):
            kwargs["creationflags"] = no_window
        directory = os.environ.get("NEOCLIP_FFMPEG_DIR")
        if directory and isinstance(args, (list, tuple)) and args:
            name = str(args[0])
            if name.lower() in _TOOL_NAMES:
                exe = os.path.join(directory, name if name.lower().endswith(".exe") else name + ".exe")
                if os.path.isfile(exe):
                    args = [exe, *args[1:]]
        original(self, args, *rest, **kwargs)

    subprocess.Popen.__init__ = patched
    _patched = True


# ----------------------------------------------- Windows resource sampling
def windows_cpu_times():
    """(idle, total) system CPU time in 100 ns units, or None."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    idle, kernel, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
    if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel),
                                                 ctypes.byref(user)):
        return None
    value = lambda t: (t.dwHighDateTime << 32) | t.dwLowDateTime  # noqa: E731
    return value(idle), value(kernel) + value(user)  # kernel time includes idle


def _process_rss(handle) -> int | None:
    import ctypes
    from ctypes import wintypes

    class Counters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
            (name, ctypes.c_size_t) for name in (
                "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]
    counters = Counters()
    counters.cb = ctypes.sizeof(Counters)
    psapi = ctypes.WinDLL("psapi")
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
    if psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
        return int(counters.WorkingSetSize)
    return None


def windows_memory() -> dict:
    """mem_used_mb / mem_total_mb / app_rss_mb like the Linux /proc sampler."""
    if os.name != "nt":
        return {}
    import ctypes
    from ctypes import wintypes

    class Status(ctypes.Structure):
        _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD)] + [
            (name, ctypes.c_ulonglong) for name in (
                "ullTotalPhys", "ullAvailPhys", "ullTotalPageFile", "ullAvailPageFile",
                "ullTotalVirtual", "ullAvailVirtual", "ullAvailExtendedVirtual")]
    result = {}
    status = Status()
    status.dwLength = ctypes.sizeof(Status)
    if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        result["mem_used_mb"] = round((status.ullTotalPhys - status.ullAvailPhys) / 1048576)
        result["mem_total_mb"] = round(status.ullTotalPhys / 1048576)
    kernel32 = ctypes.windll.kernel32
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    rss = _process_rss(kernel32.GetCurrentProcess())
    if rss is not None:
        result["app_rss_mb"] = round(rss / 1048576)
    return result


def windows_process_rss(image_name: str) -> list[int] | None:
    """Working-set bytes of every running process with this exe name."""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snapshot or snapshot == wintypes.HANDLE(-1).value:
        return None
    sizes = []
    try:
        entry = Entry()
        entry.dwSize = ctypes.sizeof(Entry)
        ok = kernel32.Process32FirstW(wintypes.HANDLE(snapshot), ctypes.byref(entry))
        while ok:
            if entry.szExeFile.lower() == image_name.lower():
                handle = kernel32.OpenProcess(0x1000 | 0x0010, False, entry.th32ProcessID)
                if handle:
                    try:
                        rss = _process_rss(handle)
                        if rss is not None:
                            sizes.append(rss)
                    finally:
                        kernel32.CloseHandle(handle)
            ok = kernel32.Process32NextW(wintypes.HANDLE(snapshot), ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(wintypes.HANDLE(snapshot))
    return sizes
