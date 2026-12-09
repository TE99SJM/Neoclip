# NeoClip V2.2.1 for Windows — Test report (CIDER Review)

Branch `windows/v2.2.1`. Exe built from commit `edf62a1` by GitHub Actions run
[48390721834](https://github.com/TE99SJM/Neoclip/actions/runs/48390721834)
(windows-latest, Python 3.12.10, PyInstaller one-file, FFmpeg 9.1 essentials
from gyan.dev). `Neoclip.exe` SHA-256:
`b3b4a9278f196e4adf447a5fa4d7edd02c939cb9e927ff99e12f986a1de9c818` (about 95 MB).

Only checks that were actually run are listed as passed.

## Verified in the Linux sandbox (Python 3.14, FFmpeg 8.0.1)

- `ruff check app desktop` + changed tests: clean.
- Full pytest: **186 passed** (157 existing + 29 new in `tests/test_desktop_settings.py`).
- `python desktop/launcher.py --selftest`: 0 failures (same checks as below).
- Settings tab in headless Chromium against the real engine with the desktop
  bridge stubbed: page self-test passed; screenshots reviewed at 1280×900 and
  the 820×700 minimum window size (invalid output folder shows a red message
  and disables Save; 1080p shows its 8000 kb/s recommendation).

## Verified on Windows (GitHub windows-latest runner, built Neoclip.exe)

- `Neoclip.exe --selftest`: **28 PASS, 0 FAIL** — settings validation (valid
  folders, output inside video folder refused, missing folder refused, invalid
  preview quality refused, quality/CPU mapping), queue file locking (msvcrt),
  background-encoder pause/resume with NtSuspendProcess (frames frozen while
  paused, continue after), library-scan helper process finds a video in a
  subfolder, **360p / 600 kb/s preview built and probed at 360 px high** with its
  own cache `360-continuous-v1-q360p-600k-a96k`, playlist served, clip added,
  audio-only clip added, queued clip edited, individual + reel render done,
  source renamed to "… clipped", resource diagnostics, three playable MP4s,
  audio-only clip at the configured 1280×720 picture.
- `Neoclip.exe --gui-selftest`: **passed** in real WebView2 — tabs present,
  Settings form loaded, validation OK, bit-rate help updates, unsaved-change
  detection, Editor view visible, local hls.js loaded.
- Desktop unit tests on Windows: passed.
- Full pytest on Windows: 184 passed, 2 failed (both informational, see below).
- Hardware detection on the runner (no GPU): NVIDIA, Intel and AMD reported
  "No compatible device or driver found"; ladder fell back to CPU as designed.

## Bugs found by the Windows run and fixed

1. Home page failed to load (text read with the Windows cp1252 default) — the
   window stayed blank. All engine text I/O is now UTF-8.
2. Automatic "clipped" rename after a render failed (Linux-only `renameat2`).
   Windows now uses `os.rename`, which never overwrites an existing file.
3. Resource diagnostics were Linux-only (`/proc`); Windows equivalents added.
4. pywebview stalled trying to expose the native window through the JS bridge;
   the reference is now private.

## Known items (not fixed in this build)

- `test_real_continuous_audio_video_and_routes[6.01 s @ 25 fps]` fails on
  Windows/FFmpeg 9.1: the test expects an audio packet in a 10 ms final
  segment. Passes on Linux/FFmpeg 8. Playback of normal-length videos is not
  affected (the exe self-test preview and renders passed).
- `test_real_http_playback_during_continuous_build` on Windows: FFmpeg's own
  HTTP test client logs "Error number -10053" (connection closed) while still
  decoding every frame with exit code 0. The app's player (hls.js) does not use
  this client.
- The exe is not code-signed: SmartScreen shows "Windows protected your PC" once.

## Must verify on your PC (not possible here)

- Launch by double-click, first-run Settings, Browse dialogs, Save & restart.
- Your real video folder, a mapped drive or `\\NAS\share` path.
- GTX 1660 Super: hardware test shows NVIDIA "Working"; previews use NVENC.
- Preview sizes above 360p on long game film; disk use of the preview cache.
- Close-while-rendering confirmation; "NeoClip is already open" second launch.
