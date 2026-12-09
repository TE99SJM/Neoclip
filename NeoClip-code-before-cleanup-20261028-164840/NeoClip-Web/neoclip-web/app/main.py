import asyncio
import errno
import logging
import math
import os
import re
import shutil
import tempfile
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .continuous_proxy import ContinuousProxyManager
from .deletion import VideoChangedError, fingerprint, remove_video
from .diagnostics import (
    Stopwatch,
    diag,
    resource_sample,
    sample_while_busy,
    storage_error,
)
from .gui_diagnostics import configure_gui_diagnostics, gui_diagnostics_enabled
from .library import VideoLibrary
from .library_scan import scan_directory
from .metadata import VideoMetadata
from .persistent_proxy import RETENTION_DAYS
from .player_diagnostics import player_diagnostics_router
from .preview_startup import preview_startup
from .proxies import (
    PIPELINES,
    PROXY_AUDIO_KBPS,
    PROXY_HEIGHT,
    PROXY_VIDEO_KBPS,
    THREADS,
    choose_pipeline,
    pipeline_args,
    video_codec_args,
)
from .queue_store import QueueStore
from .renaming import MediaRenamer, clipped_name


@asynccontextmanager
async def lifespan(app):
    try:
        await asyncio.to_thread(media_renamer().recover)
    except Exception:
        logging.getLogger(__name__).exception("Could not complete a pending file rename")
    library_index.start()
    proxies.reaper = asyncio.create_task(proxies.reap())
    proxies.start_background()
    sampler = asyncio.create_task(sample_while_busy(
        lambda: bool(proxies.running) or render_busy(),
        {"data": DATA_ROOT, "exports": EXPORT_ROOT, "media": MEDIA_ROOT},
        process_counts,
    ))
    diag.event("System", "NeoClip started", build=APP_BUILD,
               pause_mode=proxies.pause_mode, max_suspended=proxies.max_suspended)
    yield
    sampler.cancel()
    await proxies.close()
    await library_index.close()
    await video_metadata.close()
    if render_task and not render_task.done():
        render_task.cancel()
        await asyncio.gather(render_task, return_exceptions=True)


app = FastAPI(title="NeoClip" if os.getenv("NEOCLIP_DESKTOP") == "1" else "NeoClip 240",
              lifespan=lifespan)
APP_BUILD = "2.2.1"
app.include_router(player_diagnostics_router(APP_BUILD))
if origins := os.getenv("NEOCLIP_CORS_ORIGINS"):
    # Optional for a separate private preview frontend; disabled in Compose.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins.split(","),
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Content-Type"],
    )


MEDIA_ROOT = Path(os.getenv("MEDIA_ROOT", "/media")).resolve()
EXPORT_ROOT = Path(os.getenv("EXPORT_ROOT", "/exports")).resolve()
DATA_ROOT = Path(os.getenv("DATA_ROOT", "/data")).resolve()
WEB_ROOT = Path(__file__).parent / "web"
QUEUE_FILE = Path(os.getenv("NEOCLIP_QUEUE_FILE", str(DATA_ROOT / "neoclip_queue.json")))
PROXY_ROOT = DATA_ROOT / "proxies"
DESKTOP = os.getenv("NEOCLIP_DESKTOP", "0") == "1"
ALLOW_DELETE = os.getenv("NEOCLIP_ALLOW_DELETE", "1") != "0"

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".m4v", ".avi", ".webm"}

DATA_ROOT.mkdir(parents=True, exist_ok=True)
PROXY_ROOT.mkdir(parents=True, exist_ok=True)
try:
    EXPORT_ROOT.mkdir(parents=True, exist_ok=True)
except OSError:
    # A missing drive/NAS must not stop the editor (or Windows Settings) from
    # opening; rendering reports the problem when it needs the folder.
    logging.getLogger(__name__).warning("Output folder is unavailable: %s", EXPORT_ROOT)


class SourceRequest(BaseModel):
    path: str
    native_vod: bool = False
    current_time: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)


class RenameRequest(BaseModel):
    path: str
    name: str


class ClipRequest(BaseModel):
    path: Optional[str] = None
    name: str = ""
    start_s: float = Field(ge=0, allow_inf_nan=False)
    end_s: float = Field(gt=0, allow_inf_nan=False)
    audio_only: bool = False


class ClipUpdateRequest(BaseModel):
    path: str
    name: str = Field(max_length=300)
    start_s: float = Field(ge=0, allow_inf_nan=False)
    end_s: float = Field(gt=0, allow_inf_nan=False)
    audio_only: bool = False


class RenderRequest(BaseModel):
    path: Optional[str] = None
    mode: str = "individual"
    prefix: str = "neoclip_output"


class EditorSessionRequest(BaseModel):
    path: str
    current_time: float = Field(default=0, ge=0, allow_inf_nan=False)
    mark_in: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    mark_out: Optional[float] = Field(default=None, ge=0, allow_inf_nan=False)
    clip_name: str = ""
    render_mode: str = "individual"
    prefix: str = "neoclip_output"


state = {
    "source_path": "",
    "queues": {},
    "editor_sessions": {},
}

render_state = {
    "status": "idle",
    "progress": 0,
    "message": "Idle",
    "current_file": "",
    "error": "",
    "job_id": "",
    "clip_ids": [],
}
# Pending render jobs (FIFO). Clips are snapshotted when each job starts.
render_queue: list[dict] = []
current_render: Optional[asyncio.Task] = None
AUDIO_ONLY_SIZE = os.getenv("NEOCLIP_AUDIO_ONLY_SIZE", "1280x720")
MIN_CLIP_SECONDS = 0.1
RESERVED_NAMES = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                  *(f"LPT{i}" for i in range(1, 10))}

media_change_lock = asyncio.Lock()
deleting_paths = set()
render_task: Optional[asyncio.Task] = None
render_process: Optional[asyncio.subprocess.Process] = None


def encoder_label(encoder: str) -> str:
    return {
        "h264_nvenc": "NVIDIA NVENC",
        "h264_qsv": "Intel QuickSync",
        "h264_amf": "AMD AMF",
        "libx264": "CPU (libx264)",
    }.get(encoder, encoder)


def render_busy() -> bool:
    return render_task is not None and not render_task.done()


def process_counts() -> dict:
    return {
        **proxies.process_counts(),
        "render_active": 1 if render_process and render_process.returncode is None else 0,
        "render_queued": len(render_queue),
        "probe_processes": max(0, len(proxies.processes) - len(proxies.running)),
    }


def clip_name_error(value: str) -> str:
    """Return a readable reason when a clip name cannot become a filename."""
    name = value.strip()
    if not name:
        return "Enter a clip name."
    if len(name) > 120:
        return "Clip names can be at most 120 characters."
    if re.search(r'[<>:"/\\|?*\x00-\x1F]', name):
        return 'Clip names cannot contain < > : " / \\ | ? * or control characters.'
    if name.endswith("."):
        return "Clip names cannot end with a period."
    if name.split(".")[0].upper() in RESERVED_NAMES:
        return "That name is reserved by Windows. Choose another clip name."
    return ""


def sanitize_filename(value: str) -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1F]', "_", value).strip().strip(".")
    return value or "clip"


def resolve_media_path(relative_path: str) -> Path:
    candidate = (MEDIA_ROOT / relative_path).resolve()

    try:
        candidate.relative_to(MEDIA_ROOT)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid media path") from exc

    if not candidate.exists() or not candidate.is_file():
        raise HTTPException(status_code=404, detail="Media file not found")

    return candidate


video_metadata = VideoMetadata(DATA_ROOT / "video_metadata.json", resolve_media_path)
proxies = ContinuousProxyManager(PROXY_ROOT, resolve_media_path)
native_proxies = proxies  # Same durable 240p jobs for Safari and other browsers.
app.include_router(proxies.router())
app.mount("/static", StaticFiles(directory=WEB_ROOT), name="static")


@app.get("/manifest.webmanifest")
async def manifest():
    return FileResponse(
        WEB_ROOT / "manifest.webmanifest", media_type="application/manifest+json"
    )


@app.get("/sw.js")
async def service_worker():
    return FileResponse(
        WEB_ROOT / "sw.js",
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"},
    )


def active_clips() -> list[dict]:
    source_path = state["source_path"]
    if not source_path:
        return []

    queues = state["queues"]
    clips = queues.setdefault(source_path, [])
    return clips


def default_editor_session() -> dict:
    return {
        "current_time": 0.0,
        "mark_in": None,
        "mark_out": None,
        "clip_name": "",
        "render_mode": "individual",
        "prefix": "neoclip_output",
    }


def normalize_editor_session(value: object) -> dict:
    session = default_editor_session()
    if not isinstance(value, dict):
        return session

    for key in ("current_time", "mark_in", "mark_out"):
        raw_value = value.get(key)
        if raw_value is None and key != "current_time":
            session[key] = None
            continue

        try:
            parsed = float(raw_value or 0)
        except (TypeError, ValueError):
            parsed = 0.0

        session[key] = max(0.0, parsed) if math.isfinite(parsed) else 0.0

    session["clip_name"] = str(value.get("clip_name", ""))[:250]

    render_mode = str(value.get("render_mode", "individual"))
    session["render_mode"] = (
        render_mode if render_mode in {"individual", "reel", "both"} else "individual"
    )

    session["prefix"] = (
        str(value.get("prefix", "neoclip_output"))[:250] or "neoclip_output"
    )
    return session


def editor_session_for(source_path: str) -> dict:
    if not source_path:
        return default_editor_session()

    sessions = state["editor_sessions"]
    session = normalize_editor_session(sessions.get(source_path))
    sessions[source_path] = session
    return session


def state_response() -> dict:
    clip_counts = {
        source_path: len(clips)
        for source_path, clips in state["queues"].items()
        if isinstance(clips, list) and clips
    }

    return {
        "build": APP_BUILD,
        "source_path": state["source_path"],
        "clips": list(active_clips()),
        "clip_counts": clip_counts,
        "total_queued_clips": sum(clip_counts.values()),
        "current_session": dict(editor_session_for(state["source_path"])),
    }


_queue_store = None


def queue_store():
    global _queue_store
    if (_queue_store is None or _queue_store.path != QUEUE_FILE
            or _queue_store.state is not state):
        _queue_store = QueueStore(QUEUE_FILE, state)
    return _queue_store


def save_queue() -> None:
    queue_store().save()


def load_queue() -> None:
    queue_store().refresh(startup=True)


def refresh_queue(path=None):
    store = queue_store()
    store.refresh()
    if path is not None:
        state["source_path"] = store.resolve(path)


def render_lease():
    try:
        return queue_store().acquire_render()
    except BlockingIOError as exc:
        raise HTTPException(409, "A render or file change is running in the other NeoClip app. Wait for it to finish.") from exc


load_queue()


library_index = VideoLibrary(MEDIA_ROOT, DATA_ROOT / "video_library.json")


async def remove_missing_proxy(path):
    if path not in deleting_paths:
        await proxies.delete_path(path)


library_index.on_remove = remove_missing_proxy


def media_renamer():
    return MediaRenamer(
        root=MEDIA_ROOT, data_root=DATA_ROOT, state=state, save_state=save_queue,
        move_state=queue_store().rename,
        managers=[proxies, proxies.legacy], library=library_index, metadata=video_metadata,
        lock=media_change_lock, busy=deleting_paths,
        rendering=lambda path: render_state.get("source_path") == path
        and render_task is not None and not render_task.done(),
    )


@app.post("/api/media/rename")
async def rename_media(request: RenameRequest):
    refresh_queue()
    with render_lease():
        return await media_renamer().rename(queue_store().resolve(request.path), request.name)


def list_videos() -> list[dict]:
    """Synchronous diagnostic helper; HTTP requests use the background index."""
    results = []
    folders = ["."]
    while folders:
        try:
            for record in scan_directory(MEDIA_ROOT, folders.pop()):
                if "file" in record:
                    results.append(record["file"])
                elif "directory" in record:
                    folders.append(record["directory"])
        except OSError:
            continue
    return sorted(results, key=lambda item: item["path"].lower())


async def run_ffmpeg(
    args: list[str],
    duration_s: float,
    progress_start: float,
    progress_span: float,
) -> None:
    global render_process

    render_process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )

    assert render_process.stdout is not None

    process = render_process
    recent = []
    logged_quarter = int(render_state.get("progress", 0)) // 25
    diag.event("Render", "ffmpeg started", video=render_state.get("source_path"), job=render_state.get("job_id"), pid=process.pid,
               file=render_state.get("current_file"))
    try:
        while True:
            line_bytes = await process.stdout.readline()
            if not line_bytes:
                break
            line = line_bytes.decode(errors="replace").strip()
            recent.append(line)
            recent = recent[-35:]
            if line.startswith("out_time_us="):
                try:
                    elapsed = int(line.split("=", 1)[1]) / 1_000_000
                    fraction = min(elapsed / max(duration_s, 0.001), 1.0)
                    render_state["progress"] = min(
                        99, int(progress_start + fraction * progress_span)
                    )
                    if render_state["progress"] // 25 > logged_quarter:
                        logged_quarter = render_state["progress"] // 25
                        diag.event("Render", "progress", video=render_state.get("source_path"),
                                   job=render_state.get("job_id"),
                                   progress_pct=render_state["progress"],
                                   file=render_state.get("current_file"))
                except ValueError:
                    pass
        code = await process.wait()
        diag.event("Render", "ffmpeg exited", video=render_state.get("source_path"), job=render_state.get("job_id"), pid=process.pid,
                   exit_code=code, level=logging.WARNING if code else logging.INFO)
        if code != 0:
            raise RuntimeError("FFmpeg failed: " + " | ".join(recent))
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()
        render_process = None


async def render_individual(
    source: Path,
    clips: list[dict],
    prefix: str,
    source_has_audio: bool,
    progress_start: float,
    progress_span: float,
    video_encoder: str,
    output_dir: Optional[Path] = None,
    container: str = "mp4",
) -> list[Path]:
    output_dir = output_dir or EXPORT_ROOT / sanitize_filename(source.stem)
    output_dir.mkdir(parents=True, exist_ok=True)
    outputs = []

    total_duration = sum(float(c["end_s"]) - float(c["start_s"]) for c in clips)
    completed_duration = 0.0

    for index, clip in enumerate(clips, start=1):
        start_s = float(clip["start_s"])
        end_s = float(clip["end_s"])
        duration = end_s - start_s
        clip_name = sanitize_filename(str(clip.get("name") or f"clip_{index:03d}"))
        output_path = output_dir / f"{prefix}_{index:03d}_{clip_name}.{container}"

        render_state["message"] = f"Rendering clip {index}/{len(clips)}"
        render_state["current_file"] = output_path.name

        clip_start_progress = (
            progress_start
            + (completed_duration / max(total_duration, 0.001)) * progress_span
        )

        clip_progress_span = (duration / max(total_duration, 0.001)) * progress_span

        if clip.get("audio_only"):
            if not source_has_audio:
                raise RuntimeError(
                    f"Clip {index} ({clip_name}) is audio only, but this video has no audio track"
                )
            args = audio_only_args(source, start_s, duration)
            args += ["-f", "mpegts"] if container == "ts" else ["-movflags", "+faststart"]
            args += ["-progress", "pipe:1", "-nostats", str(output_path)]
            await run_ffmpeg(args, duration, clip_start_progress, clip_progress_span)
            completed_duration += duration
            outputs.append(output_path)
            continue

        before, after = pipeline_args(video_encoder, height=None)
        args = [
            "-hide_banner",
            "-nostdin",
            "-y",
            "-filter_threads",
            str(THREADS),
            "-ss",
            str(start_s),
            *before,
            "-i",
            str(source),
            "-t",
            str(duration),
            "-map",
            "0:v:0",
            *after,
            "-r",
            "30",
        ]

        if source_has_audio:
            args += [
                "-map",
                "0:a:0",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                "-ar",
                "48000",
                "-ac",
                "2",
            ]
        else:
            args += ["-an"]

        args += ["-f", "mpegts"] if container == "ts" else ["-movflags", "+faststart"]
        args += [
            "-progress",
            "pipe:1",
            "-nostats",
            str(output_path),
        ]

        await run_ffmpeg(
            args,
            duration,
            clip_start_progress,
            clip_progress_span,
        )

        completed_duration += duration
        outputs.append(output_path)
    return outputs


def audio_only_args(source: Path, start_s: float, duration: float) -> list[str]:
    """Black H.264 picture + the source's AAC audio for one clip segment.

    libx264 encodes a black frame very cheaply, so this path leaves NVENC to
    proxy generation. ``apad`` + ``-t`` keeps audio and video the same length.
    """
    return [
        "-hide_banner", "-nostdin", "-y",
        "-f", "lavfi", "-i", f"color=c=black:s={AUDIO_ONLY_SIZE}:r=30",
        "-ss", str(start_s), "-i", str(source),
        "-map", "0:v:0", "-map", "1:a:0",
        "-t", str(duration),
        "-c:v", "libx264", "-preset", "veryfast", "-tune", "stillimage", "-crf", "30",
        "-pix_fmt", "yuv420p", "-profile:v", "high", "-level:v", "4.0",
        "-r", "30", "-g", "60", "-threads", str(THREADS),
        "-af", "apad",
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
    ]


async def video_size(path: Path) -> tuple[int, int]:
    from .proxies import capture

    code, out, _ = await capture([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(path),
    ])
    try:
        # MPEG-TS reports the stream once per program: use the first line.
        first = next(line for line in out.splitlines() if line.strip())
        width, height = (int(v) for v in first.strip().strip("x").split("x")[:2])
    except (StopIteration, ValueError):
        width, height = 1280, 720
    return max(2, width - width % 2), max(2, height - height % 2)


def mixed_join_args(listing: Path, size: tuple[int, int], encoder: str, output: Path) -> list[str]:
    """Join MPEG-TS parts with different picture formats using one re-encode.

    TS parts carry their own SPS/PPS, so the decoder follows each part's
    format; the scaler normalises every part to the reel's frame size.
    """
    width, height = size
    vf = (f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
          f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p")
    video = video_codec_args(encoder, None)
    return [
        "-hide_banner", "-nostdin", "-y", "-f", "concat", "-safe", "0", "-i", str(listing),
        "-map", "0:v:0", "-map", "0:a:0?", "-vf", vf, *video,
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
        "-movflags", "+faststart", "-progress", "pipe:1", "-nostats", str(output),
    ]


async def render_reel(
    source: Path,
    clips: list[dict],
    prefix: str,
    source_has_audio: bool,
    progress_start: float,
    progress_span: float,
    video_encoder: str,
) -> None:
    output_dir = EXPORT_ROOT / sanitize_filename(source.stem)
    output_dir.mkdir(parents=True, exist_ok=True)
    output_path = output_dir / f"{prefix}_reel.mp4"

    render_state["message"] = "Rendering highlight reel"
    render_state["current_file"] = output_path.name

    # Render sequentially instead of opening N decoders/filter graphs at once.
    # Joining matched H.264/AAC intermediates requires no second video encode.
    kinds = {bool(c.get("audio_only")) for c in clips}
    mixed = len(kinds) > 1
    with tempfile.TemporaryDirectory(prefix="reel-", dir=EXPORT_ROOT) as temp:
        pieces = await render_individual(
            source,
            clips,
            "part",
            source_has_audio,
            progress_start,
            progress_span * (0.8 if mixed else 0.95),
            video_encoder,
            Path(temp),
            container="ts" if mixed else "mp4",
        )
        listing = Path(temp) / "concat.txt"
        listing.write_text(
            "".join("file '" + p.name.replace("'", "'\\''") + "'\n" for p in pieces),
            encoding="utf-8",
        )
        total_duration = sum(float(c["end_s"]) - float(c["start_s"]) for c in clips)
        if mixed:
            # Standard and audio-only parts differ in size/encoder: re-encode once.
            first = next(i for i, c in enumerate(clips) if not c.get("audio_only"))
            size = await video_size(pieces[first])
            render_state["message"] = "Joining highlight reel (mixed standard and audio-only clips)"
            await run_ffmpeg(
                mixed_join_args(listing, size, video_encoder, output_path),
                total_duration,
                progress_start + progress_span * 0.8,
                progress_span * 0.2,
            )
            return
        args = [
            "-hide_banner",
            "-nostdin",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(listing),
            "-map",
            "0",
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            "-progress",
            "pipe:1",
            "-nostats",
            str(output_path),
        ]
        await run_ffmpeg(
            args,
            total_duration,
            progress_start + progress_span * 0.95,
            progress_span * 0.05,
        )


async def render_job(
    mode: str, prefix: str, rendered_source: str, clips: list[dict], job_id: str = ""
) -> None:
    watch = Stopwatch()
    job_id = job_id or uuid.uuid4().hex[:12]
    try:
        render_state.update(
            status="rendering",
            progress=0,
            message="Preparing render",
            current_file="",
            error="",
            source_path=rendered_source,
            renamed_from="", renamed_to="", rename_warning="",
            job_id=job_id, clip_ids=[c.get("id") for c in clips],
        )
        diag.event("Render", "rendering started", video=rendered_source, job=job_id,
                   mode=mode, clips=len(clips),
                   audio_only_clips=sum(1 for c in clips if c.get("audio_only")),
                   queued_after=len(render_queue))

        source = resolve_media_path(rendered_source)
        rendered_fingerprint = await asyncio.to_thread(fingerprint, source)
        prefix = sanitize_filename(prefix)
        source_has_audio = (await proxies.probe(source))[1]
        video_encoder, label, failures = await choose_pipeline(
            source, float(clips[0]["start_s"]), height=None
        )
        render_state.update(pipeline=label, fallback_reason=" | ".join(failures))
        render_state["message"] = f"Using {label}"

        async def run_with(encoder: str) -> None:
            if mode == "individual":
                await render_individual(
                    source, clips, prefix, source_has_audio, 0, 100, encoder
                )
            elif mode == "reel":
                await render_reel(
                    source, clips, prefix, source_has_audio, 0, 100, encoder
                )
            elif mode == "both":
                await render_individual(
                    source, clips, prefix, source_has_audio, 0, 50, encoder
                )
                await render_reel(
                    source, clips, prefix, source_has_audio, 50, 50, encoder
                )
            else:
                raise RuntimeError("Unknown render mode")

        try:
            await run_with(video_encoder)
        except Exception as render_exc:
            # If the GPU encoder fails on this source, retry once on the CPU
            # instead of failing the whole render.
            from .proxies import REQUIRE_GPU

            if video_encoder == "cpu" or REQUIRE_GPU:
                raise
            render_state["message"] = (
                f"{encoder_label(video_encoder)} failed; retrying with CPU (libx264)"
            )
            video_encoder = "cpu"
            render_state.update(
                pipeline="CPU fallback (limited threads)",
                fallback_reason=str(render_exc),
            )
            await run_with(video_encoder)

        render_state.update(status="finalizing", progress=99,
                            message="Finishing render and updating filename", current_file="")

        # Remove only the rendered snapshot, not newly queued clips or a
        # different video's queue selected while this job was running.
        refresh_queue()
        remaining = state["queues"].get(rendered_source, [])
        for clip in clips:
            if clip in remaining:
                remaining.remove(clip)
        save_queue()
        warning = ""
        if not state["queues"].get(rendered_source):
            try:
                renamed = await media_renamer().rename(
                    rendered_source, clipped_name(rendered_source),
                    after_render=True, expected=rendered_fingerprint,
                )
                warning = renamed.get("warning", "")
                if renamed["path"] != rendered_source:
                    render_state.update(renamed_from=rendered_source, renamed_to=renamed["path"],
                                        source_path=renamed["path"])
            except Exception as exc:
                # The exports succeeded. A name conflict/NAS permission error
                # must not misreport that success or cause duplicate rendering.
                warning = "Clips saved, but the source filename was not updated: " + str(getattr(exc, "detail", exc))
        render_state.update(status="done", progress=100, current_file="", error="",
                            rename_warning=warning, clip_ids=[],
                            message="Render complete" + (" — " + warning if warning else ""))
        diag.event("Render", "rendering complete", video=rendered_source, job=job_id,
                   duration_s=round(watch.ms / 1000, 2), clips=len(clips),
                   pipeline=render_state.get("pipeline"), warning=warning)

    except asyncio.CancelledError:
        render_state.update(
            status="cancelled",
            message="Render cancelled",
            current_file="",
            clip_ids=[],
        )
        diag.event("Render", "rendering cancelled", video=rendered_source, job=job_id,
                   duration_s=round(watch.ms / 1000, 2))
        raise

    except Exception as exc:  # noqa: BLE001 -- job boundary reports failures to the UI
        render_state.update(
            status="error",
            message="Render failed",
            current_file="",
            error=str(exc),
            clip_ids=[],
        )
        diag.event("Render", "rendering failed", video=rendered_source, job=job_id,
                   error=str(exc)[-400:], duration_s=round(watch.ms / 1000, 2),
                   level=logging.WARNING)


@app.get("/", response_class=HTMLResponse)
async def home() -> HTMLResponse:
    return HTMLResponse(
        configure_gui_diagnostics((WEB_ROOT / "index.html").read_text(encoding="utf-8")),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/files")
async def get_files(details: bool = False) -> JSONResponse:
    library_index.start()
    listing = library_index.snapshot()
    listing["files"] = video_metadata.enrich(listing["files"], MEDIA_ROOT)
    return JSONResponse(
        listing if details else listing["files"], headers={"Cache-Control": "no-store"},
    )


@app.get("/api/media")
async def get_media(path: str) -> FileResponse:
    if path in deleting_paths:
        raise HTTPException(409, "This video is being deleted")
    media_path = resolve_media_path(path)

    return FileResponse(
        media_path,
        filename=media_path.name,
        content_disposition_type="inline",
    )


@app.post("/api/source")
async def select_source(request: SourceRequest) -> dict:
    async with preview_startup(request.path):
        refresh_queue()
        request.path = queue_store().resolve(request.path)
        if request.path in deleting_paths:
            raise HTTPException(409, "This video is being deleted")
        diag.event("Selection", "video selected", video=request.path,
                   resume_s=request.current_time)
        if render_busy():
            diag.event("Render", "rendering continues; source selection changed",
                       video=render_state.get("source_path"), job=render_state.get("job_id"),
                       selected=request.path)
        async with media_change_lock:
            watch = Stopwatch()
            try:
                await asyncio.to_thread(resolve_media_path, request.path)
            except OSError as error:
                diag.event("Storage", "source access failed", video=request.path,
                           duration_ms=watch.ms, error=storage_error(error),
                           level=logging.WARNING)
                raise
            except HTTPException as error:
                diag.event("Storage", "source not available", video=request.path,
                           duration_ms=watch.ms, status=error.status_code)
                raise
            diag.event("Storage", "source access completed", video=request.path,
                       duration_ms=watch.ms,
                       level=logging.WARNING if watch.ms > 2000 else logging.INFO)

            state["source_path"] = request.path
            state["queues"].setdefault(request.path, [])
            session = editor_session_for(request.path)
            save_queue()
            start = (
                request.current_time
                if request.current_time is not None
                else session["current_time"]
            )
            watch = Stopwatch()
            proxy = await proxies.start(request.path, start)
            diag.event("Selection", "preview prepared", video=request.path, job=proxy["id"],
                       duration_ms=watch.ms, state=proxy.get("build_status"),
                       position=proxy.get("queue_position"), pipeline=proxy.get("pipeline"))
            if start >= proxy["duration"] - 0.25:
                start = 0
                state["editor_sessions"][request.path]["current_time"] = 0
                save_queue()
            return {**state_response(), "proxy": proxy}


@app.post("/api/proxy/queue")
async def queue_proxy(request: SourceRequest) -> dict:
    async with preview_startup(request.path):
        if request.path in deleting_paths:
            raise HTTPException(409, "This video is being deleted")
        job = await proxies.enqueue(request.path, request.current_time or 0)
        return proxies.view(job)


@app.post("/api/proxy/start")
async def start_proxy(request: SourceRequest) -> dict:
    async with preview_startup(request.path):
        if request.path in deleting_paths:
            raise HTTPException(409, "This video is being deleted")
        async with media_change_lock:
            return await proxies.start(request.path, request.current_time or 0)


@app.post("/api/media/delete")
async def delete_media(request: SourceRequest) -> dict:
    global render_task

    relative_path = request.path
    if not ALLOW_DELETE:
        raise HTTPException(403, "Deleting source videos is turned off in Settings.")
    if relative_path in deleting_paths:
        raise HTTPException(409, "This video is already being deleted")
    deleting_paths.add(relative_path)
    try:
        async with media_change_lock:
            source = await asyncio.to_thread(resolve_media_path, relative_path)
            expected = await asyncio.to_thread(fingerprint, source)
            async with video_metadata.pause(MEDIA_ROOT / relative_path), proxies.pause_path(relative_path):
                removed = [j for j in render_queue if j["path"] == relative_path]
                render_queue[:] = [j for j in render_queue if j["path"] != relative_path]
                if removed:
                    diag.event("Render", "queued render removed; source deleted",
                               video=relative_path, count=len(removed))
                task = (current_render if current_render is not None and not current_render.done()
                        else render_task)
                if (render_state.get("source_path") == relative_path
                        and task is not None and not task.done()):
                    task.cancel()
                    # FFmpeg's finally block closes the source before unlink.
                    await asyncio.gather(task, return_exceptions=True)

                with render_lease():
                    await remove_video(source, expected)
                await proxies.delete_path(relative_path)

                # Only discard edits and cached rows after physical deletion.
                queue_store().forget(relative_path)
                await library_index.forget(relative_path)
                await video_metadata.forget(MEDIA_ROOT / relative_path)
                return {"ok": True, "deleted": relative_path, "exists": False}
    except VideoChangedError as exc:
        raise HTTPException(409, "The video changed during deletion. Review it before trying again.") from exc
    except PermissionError as exc:
        raise HTTPException(409, "The NAS denied deletion. Check the share's delete permission and that /media is writable.") from exc
    except OSError as exc:
        if exc.errno in {errno.EAGAIN, errno.EBUSY}:
            raise HTTPException(409, "The NAS is still busy or the video is in use. Stop other playback or transfers, wait a moment, then try Delete again. Your clips and marks have been kept.") from exc
        raise HTTPException(500, f"The video could not be deleted from disk: {exc}") from exc
    finally:
        deleting_paths.discard(relative_path)


@app.get("/api/state")
async def get_state(path: Optional[str] = None) -> dict:
    refresh_queue(path)
    return state_response()


@app.post("/api/session")
async def save_editor_session(request: EditorSessionRequest) -> dict:
    refresh_queue()
    request.path = queue_store().resolve(request.path)
    if request.path in deleting_paths:
        raise HTTPException(409, "This video is being changed")
    resolve_media_path(request.path)

    if request.render_mode not in {"individual", "reel", "both"}:
        raise HTTPException(status_code=400, detail="Invalid render mode")

    session = normalize_editor_session(
        {
            "current_time": request.current_time,
            "mark_in": request.mark_in,
            "mark_out": request.mark_out,
            "clip_name": request.clip_name,
            "render_mode": request.render_mode,
            "prefix": request.prefix,
        }
    )
    state["editor_sessions"][request.path] = session
    save_queue()
    return {"saved": True, "session": dict(session)}


@app.post("/api/clips")
async def add_clip(request: ClipRequest) -> dict:
    refresh_queue(request.path)
    if state["source_path"]:
        resolve_media_path(state["source_path"])
    if state["source_path"] in deleting_paths:
        raise HTTPException(409, "This video is being changed")
    if not state["source_path"]:
        raise HTTPException(status_code=400, detail="Select a video first")

    if request.end_s <= request.start_s:
        raise HTTPException(status_code=400, detail="OUT must be after IN")
    if request.audio_only:
        await require_audio(state["source_path"])

    clips = active_clips()
    name = request.name.strip() or f"clip_{len(clips) + 1:03d}"

    clip = {
        "id": uuid.uuid4().hex,
        "name": name,
        "start_s": request.start_s,
        "end_s": request.end_s,
    }
    if request.audio_only:
        clip["audio_only"] = True
    clips.append(clip)

    save_queue()
    diag.event("Queue", "clip added", video=state["source_path"], job=clip["id"][:12],
               audio_only=request.audio_only,
               duration_s=round(request.end_s - request.start_s, 3))
    return state_response()


async def require_audio(path: str) -> float:
    source = await asyncio.to_thread(resolve_media_path, path)
    duration, has_audio = await proxies.probe(source)
    if not has_audio:
        raise HTTPException(
            400,
            "This video has no audio track, so an audio-only clip cannot be created.",
        )
    return duration


@app.patch("/api/clips/{clip_id}")
async def update_clip(clip_id: str, request: ClipUpdateRequest) -> dict:
    """Edit a queued clip in place; its ID and queue position are preserved."""
    refresh_queue()
    path = queue_store().resolve(request.path)
    if path in deleting_paths:
        raise HTTPException(409, "This video is being changed")
    clips = state["queues"].get(path, [])
    clip = next((c for c in clips if c.get("id") == clip_id), None)
    if clip is None:
        raise HTTPException(404, "This clip is no longer queued. It may have been rendered or removed.")
    if render_busy() and clip_id in (render_state.get("clip_ids") or []):
        raise HTTPException(409, "This clip is rendering now and cannot be edited until the render finishes.")
    if error := clip_name_error(request.name):
        raise HTTPException(400, error)
    if request.end_s <= request.start_s:
        raise HTTPException(400, "Mark Out must be after Mark In.")
    if request.end_s - request.start_s < MIN_CLIP_SECONDS:
        raise HTTPException(400, f"Clips must be at least {MIN_CLIP_SECONDS} seconds long.")
    if request.audio_only:
        duration = await require_audio(path)
    else:
        source = await asyncio.to_thread(resolve_media_path, path)
        duration = (await proxies.probe(source))[0]
    if request.end_s > duration + 0.05:
        raise HTTPException(400, f"Mark Out is after the end of the video ({duration:.3f} s).")
    # The probe awaited; re-read so a concurrent writer's changes are not lost.
    refresh_queue()
    clip = next((c for c in state["queues"].get(path, []) if c.get("id") == clip_id), None)
    if clip is None:
        raise HTTPException(404, "This clip is no longer queued. It may have been rendered or removed.")
    if render_busy() and clip_id in (render_state.get("clip_ids") or []):
        raise HTTPException(409, "This clip is rendering now and cannot be edited until the render finishes.")
    before = dict(clip)
    clip.update(name=request.name.strip(), start_s=request.start_s, end_s=request.end_s)
    if request.audio_only:
        clip["audio_only"] = True
    else:
        clip.pop("audio_only", None)
    save_queue()
    changed = sorted(k for k in {*before, *clip} if before.get(k) != clip.get(k))
    diag.event("Queue", "clip edited", video=path, job=clip_id[:12], changed=",".join(changed))
    if request.path != state["source_path"]:
        return {**state_response(), "edited_clip": clip}
    return state_response()


@app.delete("/api/clips/{index}")
async def delete_clip(index: int, path: Optional[str] = None, clip_id: Optional[str] = None) -> dict:
    refresh_queue(path)
    if state["source_path"] in deleting_paths:
        raise HTTPException(409, "This video is being changed")
    clips = active_clips()

    if clip_id is not None:
        index = next((i for i, clip in enumerate(clips) if clip.get("id") == clip_id), -1)

    if index < 0 or index >= len(clips):
        raise HTTPException(status_code=404, detail="Clip not found")

    del clips[index]

    if not clips and state["source_path"]:
        state["queues"].pop(state["source_path"], None)

    save_queue()
    return state_response()


@app.delete("/api/clips")
async def clear_clips(path: Optional[str] = None) -> dict:
    refresh_queue(path)
    if state["source_path"] in deleting_paths:
        raise HTTPException(409, "This video is being changed")
    if state["source_path"]:
        state["queues"].pop(state["source_path"], None)

    save_queue()
    return state_response()


async def wait_for_render_lease():
    while True:
        try:
            return queue_store().acquire_render()
        except BlockingIOError:
            render_state.update(status="waiting", message="Waiting for the other NeoClip app to finish rendering")
            await asyncio.sleep(5)


async def render_runner(lease, job: dict) -> None:
    """Run render jobs one at a time, independent of the selected video."""
    global current_render
    while job is not None:
        try:
            refresh_queue()
            path = queue_store().resolve(job["path"])
            clips = [dict(c) for c in state["queues"].get(path, [])]
            if not clips:
                diag.event("Render", "queued render skipped; no clips remain", video=path, job=job["id"])
            else:
                current_render = asyncio.create_task(
                    render_job(job["mode"], job["prefix"], path, clips, job["id"]))
                try:
                    await current_render
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                    # Only this job was cancelled (cancel or source deletion).
        finally:
            lease.close()
            current_render = None
        job = render_queue.pop(0) if render_queue else None
        if job is not None:
            lease = await wait_for_render_lease()


def queued_render_view() -> list[dict]:
    return [{"id": j["id"], "path": j["path"], "mode": j["mode"], "position": i}
            for i, j in enumerate(render_queue, start=1)]


@app.post("/api/render")
async def start_render(request: RenderRequest) -> dict:
    global render_task
    refresh_queue(request.path)

    if state["source_path"] in deleting_paths:
        raise HTTPException(409, "This video is being deleted")

    if not state["source_path"]:
        raise HTTPException(status_code=400, detail="Select a source video first")

    if not active_clips():
        raise HTTPException(status_code=400, detail="Add at least one clip")

    if request.mode not in {"individual", "reel", "both"}:
        raise HTTPException(400, "Invalid render mode")
    job = {"id": uuid.uuid4().hex[:12], "path": state["source_path"], "mode": request.mode,
           "prefix": request.prefix}
    if render_busy():
        if any(j["path"] == job["path"] for j in render_queue):
            raise HTTPException(409, "A render for this video is already queued")
        render_queue.append(job)
        diag.event("Render", "render queued", video=job["path"], job=job["id"],
                   position=len(render_queue), active=render_state.get("source_path"))
        return {"started": False, "queued": True, "position": len(render_queue)}
    lease = render_lease()
    refresh_queue(request.path)
    if not active_clips():
        lease.close()
        raise HTTPException(400, "These clips were already processed or removed")
    render_task = asyncio.create_task(render_runner(lease, job))
    return {"started": True, "queued": False}


@app.post("/api/render/cancel")
async def cancel_render() -> dict:
    if render_state.get("status") == "finalizing":
        return {"cancelled": False, "message": "Clips are saved; finishing filename update"}
    dropped = len(render_queue)
    render_queue.clear()
    if render_process and render_process.returncode is None:
        try:
            render_process.kill()
        except ProcessLookupError:
            pass

    if current_render and not current_render.done():
        current_render.cancel()
        await asyncio.gather(current_render, return_exceptions=True)
    if dropped:
        render_state["message"] = f"Render cancelled; {dropped} queued render(s) removed"
    diag.event("Render", "cancel requested", queued_removed=dropped)
    return {"cancelled": True, "queued_removed": dropped}


@app.get("/api/render/status")
async def get_render_status() -> dict:
    return {**render_state, "queued": queued_render_view(),
            "active": render_busy()}


@app.get("/api/diagnostics/events")
async def diagnostic_events(since: int = 0, limit: int = 300,
                            subsystem: Optional[str] = None) -> dict:
    limit = max(1, min(limit, 1000))
    return {"build": APP_BUILD, "sequence": diag.sequence,
            "events": diag.since(since, limit, subsystem)}


@app.get("/api/diagnostics/resources")
async def diagnostic_resources() -> dict:
    return {"build": APP_BUILD, **await resource_sample(
        {"data": DATA_ROOT, "exports": EXPORT_ROOT, "media": MEDIA_ROOT}, process_counts())}


QUIET_HTTP = {"/api/player/diagnostics", "/api/diagnostics/events"}


class HttpDiagnostics:
    """Pure ASGI timing wrapper: logs failed and slow API requests only."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] != "http" or not path.startswith("/api/") or path in QUIET_HTTP:
            return await self.app(scope, receive, send)
        watch = Stopwatch()
        status = {"code": 0}

        async def observed(message):
            if message["type"] == "http.response.start":
                status["code"] = message["status"]
                code, slow = status["code"], watch.ms > 2000
                failed = code >= 500 or (code >= 400 and code not in {404, 409, 410})
                if failed or slow:
                    diag.event("HTTP", "request failed" if failed else "slow response",
                               method=scope.get("method"), path=path, status=code,
                               duration_ms=watch.ms, coalesce=(path, code, failed),
                               level=logging.WARNING if failed else logging.INFO)
            await send(message)

        try:
            await self.app(scope, receive, observed)
        except Exception as error:
            diag.event("HTTP", "request raised", method=scope.get("method"), path=path,
                       duration_ms=watch.ms, error=type(error).__name__, level=logging.WARNING)
            raise


app.add_middleware(HttpDiagnostics)


@app.get("/api/status")
async def status() -> dict:
    return {
        "status": "online",
        "test_diagnostics": gui_diagnostics_enabled(),
        "media_available": MEDIA_ROOT.exists(),
        "export_available": EXPORT_ROOT.exists(),
        "ffmpeg_available": shutil.which("ffmpeg") is not None,
        "proxy_height": PROXY_HEIGHT,
        "proxy_directory": str(PROXY_ROOT),
        "queue_file": str(QUEUE_FILE),
        "build": APP_BUILD,
        "cpu_threads": THREADS,
        "active_proxy_processes": len(proxies.processes),
        **process_counts(),
        "proxy_pause_mode": proxies.pause_mode,
        "pip_note": "Browser/OS support required; open the app directly, not in an embedded frame",
    }



@app.get("/api/desktop/info")
async def desktop_info() -> dict:
    """Facts the Windows app's editor and Settings tab display."""
    return {
        "desktop": DESKTOP,
        "build": APP_BUILD,
        "build_label": os.getenv("NEOCLIP_BUILD_LABEL", APP_BUILD),
        "input_folder": str(MEDIA_ROOT),
        "output_folder": str(EXPORT_ROOT),
        "data_folder": str(DATA_ROOT),
        "input_available": MEDIA_ROOT.is_dir(),
        "output_available": EXPORT_ROOT.is_dir(),
        "allow_delete": ALLOW_DELETE,
        "proxy_height": PROXY_HEIGHT,
        "proxy_video_kbps": PROXY_VIDEO_KBPS,
        "proxy_audio_kbps": PROXY_AUDIO_KBPS,
        "proxy_cache": proxies.cache_name,
        "pipelines": [name for name, _ in PIPELINES],
        "cpu_threads": THREADS,
        "pause_mode": proxies.pause_mode,
        "audio_only_size": AUDIO_ONLY_SIZE,
        "proxy_retention_days": RETENTION_DAYS,
    }
