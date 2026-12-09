# NeoClip V2.2.1 for Windows (Neoclip.exe) — Specification and tickets (CIDER)

Branch `windows/v2.2.1`, created from `release/v2.2.1` at `971d79d` (which
branches from `neoclip-playback` at `45e6be2`, tag `v2.2.0-playback.4`).
`release/v2.2.1`, `main`, and both mserver instances (port 8000 production,
port 8001 test) are untouched. Rollback = keep using `release/v2.2.1` or
delete this branch; nothing is merged.

Canonical app copy: `NeoClip-code-before-cleanup-20261028-164840/NeoClip-Web/neoclip-web`.

## 1. Clarify — requirement brief

**Request.** "Take NeoClip v2.2.1 and turn it into Neoclip.exe … a healthy
settings tab where we can select input and output folders and such … branch
v2.2.1 to create that Windows compatible version." Follow-up: "also allow for
proxies to be changed quality in the settings menu as well."

**Current behavior (repository evidence).**
- V2.2.1 is a FastAPI + browser app run in Docker on Linux. Folders and
  tuning come from environment variables (`MEDIA_ROOT`, `EXPORT_ROOT`,
  `DATA_ROOT`, `FFMPEG_CPU_THREADS`, `NEOCLIP_PROXY_PAUSE_MODE`, …).
- POSIX-only code: `continuous_proxy.py` pauses encoders with SIGSTOP/SIGCONT;
  `queue_store.py` locks with `fcntl`; `library.py` starts the scanner as
  `python -m`, which does not exist inside a packaged exe.
- Preview (proxy) size is hard-coded to 240p (`HEIGHT = 240`, bit rate 1000k,
  audio 96k); the UI text says "240p" in several places.
- hls.js is loaded from a CDN.
- Hardware ladder is NVIDIA-only (CUDA → upload → NVENC → CPU).

**Assumptions (no blocking questions).**
1. "Windows compatible version" = one portable `Neoclip.exe` (no installer),
   with a native window (WebView2 via pywebview) around the same web UI and
   engine running on `127.0.0.1` only.
2. Settings are saved per Windows user in `%LOCALAPPDATA%\NeoClip` and applied
   by restarting the app (the engine reads its configuration at start).
3. "Proxy quality" = preview size, preview video bit rate, preview audio bit
   rate (plus retention and cache cleanup). Exports keep using the original.
4. Default preview stays 240p/1000k/96k so previews behave as on the server;
   the default cache name is unchanged, other qualities get their own cache.
5. Windows PCs may have Intel or AMD graphics, so Quick Sync and AMF are added
   after NVIDIA; CPU is always the last fallback.
6. FFmpeg is bundled (gyan.dev "release essentials", BtbN fallback).

**Invariants.** Server/Docker behavior unchanged when the new environment
variables are absent. Queue format v4, generation safety, retention, GPU-first
with CPU fallback, audio-only clips, editable queue, render independence.

## 2. Inscribe — specification and acceptance checks

| ID | Requirement | Acceptance check |
| --- | --- | --- |
| W1 | Single `Neoclip.exe` with bundled FFmpeg, UI and engine | CI builds `dist/Neoclip.exe`; `--selftest` passes on windows-latest |
| W2 | Settings tab: input, output, data folders with Browse/Open | GUI self-test sees tabs and form; Chromium check of the page |
| W3 | Live validation: input must exist/readable; output/data not equal to or inside input; output must not contain input; folders writable | Unit tests + selftest settings checks |
| W4 | Preview quality: 240–1080p, video kb/s (0 = recommended, 200–20000), audio 64–192 kb/s, retention 1–365 days, cache usage, clear other-quality previews, clear on restart | Unit tests; selftest builds a 360p/600k preview and probes segment height 360 |
| W5 | Hardware: auto/NVIDIA/Intel/AMD/CPU, detected list, re-test, CPU threads, pause mode | Unit tests for ladder; selftest logs detection on the CI runner |
| W6 | Windows compatibility: process suspend (NtSuspendProcess), msvcrt locks, helper processes via the exe, no console windows | Selftest pause/resume + lock checks; library scan finds a subfolder video |
| W7 | Save & restart; startup failure offers folder reset; one instance; logs | Code review; manual check on user PC |
| W8 | Safe close while rendering (confirm dialog) | Manual check on user PC |
| W9 | No CDN: hls.js shipped locally | Page loads with `hls_loaded: true` in GUI self-test |
| W10 | Server build unchanged by default | Full pytest suite on Linux passes |

## 3. Divide — tickets

1. T1 Platform layer `app/platform_compat.py` (suspend/resume, file locks,
   helper command, child-process window suppression, FFmpeg pinning).
2. T2 Configurable proxy quality in `app/proxies.py`, `continuous_proxy.py`,
   `persistent_proxy.py` (+ cache suffix per quality, retention env).
3. T3 Intel QSV / AMD AMF pipelines and `fallback_for`, used by `vod.py`.
4. T4 `GET /api/desktop/info`; `NEOCLIP_ALLOW_DELETE`; tolerant output-folder
   start; UI preview labels from server values; local hls.js.
5. T5 `desktop/` package: settings, hardware detection, launcher, JS bridge.
6. T6 Settings tab UI (`desktop-settings.js/.css`).
7. T7 Headless `--selftest` and window `--gui-selftest`.
8. T8 GitHub Actions Windows build `.github/workflows/build-windows-exe.yml`.
9. T9 Docs: this spec, test report, `WINDOWS.md`.

## 4. Execute — notes

- Engine runs in a thread on a Proactor event loop (asyncio subprocesses on
  Windows); port 38821 preferred, any free port otherwise.
- The packaged exe re-runs itself with `--neoclip-helper library_scan …` for the
  background scanner (there is no `python.exe` inside).
- `subprocess.Popen` is patched on Windows to add `CREATE_NO_WINDOW` and to run
  the configured `ffmpeg`/`ffprobe` instead of whatever is on `PATH`.
- Test fix: `tests/test_metadata.py` set a new mtime with `touch()`, which can
  repeat the same timestamp on coarse file clocks; it now sets one explicitly.

## 5. Review — see `docs/WINDOWS_V2.2.1_TEST_REPORT.md`.

## Command catalog additions

Format matches `TE99SJM/CIDR` `docs/cider/command-catalog.csv` (not yet copied
there; that repo is not changed by this branch).

| command_id | invocation | kind | purpose | side effects / safety |
| --- | --- | --- | --- | --- |
| neoclip-win-run | `Neoclip.exe` | desktop app | Start NeoClip for Windows | Writes `%LOCALAPPDATA%\NeoClip`; renders into the chosen output folder; "Delete this video" deletes a source file (can be hidden in Settings) |
| neoclip-win-selftest | `Neoclip.exe --selftest REPORT.txt` | self-test | Headless end-to-end check in throwaway folders | Temp folders only; exit code 0 = pass |
| neoclip-win-gui-selftest | `Neoclip.exe --gui-selftest REPORT.json` | self-test | Open the window, check the Settings tab, close | Temp profile; exit code 0 = pass |
| neoclip-win-helper | `Neoclip.exe --neoclip-helper library_scan ROOT DIR` | internal | Background folder scanner process | Read-only listing |
| neoclip-win-build | `.github/workflows/build-windows-exe.yml` | CI workflow | Build, test and upload Neoclip.exe | Runs on pushes to `windows/**`; downloads FFmpeg |
| neoclip-src-run | `python desktop/launcher.py` | dev run | Run the desktop app from source | Needs `pip install -r requirements-desktop.txt` and FFmpeg |
