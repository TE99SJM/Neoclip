# NeoClip for Windows (Neoclip.exe) — V2.2.1

Neoclip.exe is NeoClip V2.2.1 as a normal Windows program. It is one file:
no Python, Docker or FFmpeg install is needed (FFmpeg is built in).

## Requirements

- Windows 10 or 11, 64-bit.
- Microsoft Edge WebView2 Runtime. It is already part of Windows 10/11. If
  NeoClip says it is missing, install the "Evergreen Bootstrapper" from
  https://developer.microsoft.com/microsoft-edge/webview2/ and start NeoClip again.

## Start NeoClip

1. Unzip the download (right-click the ZIP > Extract All...).
2. Move `Neoclip.exe` anywhere you like, for example `Documents\NeoClip`.
3. Double-click `Neoclip.exe`.
4. Windows may show "Windows protected your PC" because the program is not
   code-signed. Click **More info** > **Run anyway**. This happens once.
5. The first start takes 5–15 seconds (the exe unpacks itself and tests your
   graphics hardware). Later starts are faster.
6. On first start the **Settings** tab opens. Pick:
   - **Video folder (input)**: where your game film lives. A mapped drive
     (`Z:\`) or a network path (`\\NAS\share\Film`) works.
   - **Output folder (finished clips)**: where rendered clips go. It must not
     be inside the video folder.
7. Click **Save & restart NeoClip**. The window closes and reopens with your
   videos listed on the **Editor** tab.

## Settings tab

| Section | What you can change |
| --- | --- |
| Folders | Video (input) folder, output folder, app-data/preview-cache folder. Browse and Open buttons. |
| Preview (proxy) quality | Preview size 240p/360p/480p/720p/1080p, video bit rate (0 = recommended), audio bit rate, how many days finished previews are kept, preview-cache usage, delete previews made at other quality settings, delete all previews on restart. |
| Hardware & performance | Automatic, NVIDIA, Intel Quick Sync, AMD AMF or CPU only; the result of the hardware test; CPU threads; how background previews pause when you switch videos. |
| Clips & rendering | Picture size for audio-only clips; show or hide "Delete this video". |
| FFmpeg | Built-in FFmpeg (recommended) or your own FFmpeg folder. |
| App | Open maximized, open the log folder, restore defaults. |

Settings are checked as you type (for example, an output folder inside the
video folder is refused) and only take effect after **Save & restart**.
Previews are only for editing; exported clips always come from the original
video at full quality. A higher preview quality takes longer to build and
uses more disk space.

## Where NeoClip keeps its files

- Settings: `%LOCALAPPDATA%\NeoClip\settings.json`
- Log: `%LOCALAPPDATA%\NeoClip\logs\neoclip.log` (Settings > App > Open log folder)
- Clip queue and previews: `%LOCALAPPDATA%\NeoClip\data` unless you choose another folder.

## Problems

- **NeoClip will not start / says a folder is unavailable**: it offers to reset
  the folders. Choose Yes, then pick the folders again in Settings.
- **"NeoClip is already open"**: only one copy runs at a time; use the open window.
- **Previews are slow**: Settings > Hardware > Test hardware again. If your
  graphics card shows "Working", choose it instead of Automatic.
- **Start over completely**: close NeoClip and delete `%LOCALAPPDATA%\NeoClip`.
  Your videos and finished clips are not in that folder and are not affected.

## Check the program yourself (optional)

Open PowerShell in the folder with Neoclip.exe and run:

```powershell
Start-Process .\Neoclip.exe -ArgumentList '--selftest', "$PWD\selftest.txt" -Wait; Get-Content .\selftest.txt
```

This uses throwaway folders (not your settings), makes a short test video,
builds a preview, renders two clips and a highlight reel, and writes PASS/FAIL
lines to `selftest.txt`. It does not touch your videos.

## Licenses

NeoClip bundles FFmpeg (GPL; see `FFMPEG-LICENSE.txt`) and hls.js (Apache-2.0;
see `hls.js-LICENSE.txt`).
