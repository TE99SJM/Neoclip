"""Continuous 240p HLS: one encoder and timestamp sequence per generation."""

import asyncio
import logging
import math
import os
import re
import shutil
import time
import uuid

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse, Response

from .diagnostics import diag, storage_error
from .persistent_proxy import PersistentProxyManager
from .platform_compat import resume_process, suspend_process
from .proxies import (
    PIPELINES,
    PROXY_AUDIO_KBPS,
    PROXY_HEIGHT,
    THREADS,
    pipeline_args,
    proxy_cache_suffix,
)
from .vod import SEGMENT_SECONDS, VodProxyManager

log = logging.getLogger(__name__)
PAUSE_MODE = os.getenv("NEOCLIP_PROXY_PAUSE_MODE", "suspend").strip().lower()
MAX_SUSPENDED = max(0, int(os.getenv("NEOCLIP_MAX_SUSPENDED_PROXIES", "2")))


class ContinuousProxyManager(PersistentProxyManager):
    height = PROXY_HEIGHT
    cache_name = "240-continuous-v1" if PROXY_HEIGHT == 240 and not proxy_cache_suffix() \
        else f"{PROXY_HEIGHT}-continuous-v1{proxy_cache_suffix()}"
    segment_wait_seconds = 20
    progress_timeout = 90
    startup_lead_seconds = 3 * SEGMENT_SECONDS

    def __init__(self, root, resolve, clock=time.time):
        super().__init__(root, resolve, clock)
        # V2.2.1 scheduler: one active encoder, the selected video first.
        self.foreground_id = None
        self.running = {}        # job id -> build task (active or suspended)
        self.suspended = set()   # job ids whose FFmpeg process is SIGSTOPped
        self.deferred = set()    # job ids cancelled on purpose (re-queued)
        self.resume_marks = {}
        self.timing = {}
        self.pause_mode = PAUSE_MODE if PAUSE_MODE in {"suspend", "restart"} else "suspend"
        self.max_suspended = MAX_SUSPENDED
        # Old test proxies retain their original expiry. They are never mixed
        # into the new manifests, and are still removed with their source.
        self.legacy = PersistentProxyManager(root, resolve, clock)
        for job in self.jobs.values():
            self.built[job["id"]] = set()
            try:
                self._published(job)
            except (OSError, RuntimeError, ValueError):
                self.built[job["id"]] = set()
            try:
                directory = self.generation_dir(job)
                intact = directory is not None and all(
                    (directory / f"segment_{index:05d}.ts").is_file()
                    and (directory / f"segment_{index:05d}.ts").stat().st_size > 0
                    for index in range(self.count(job))
                )
            except OSError:
                intact = False
            if intact and job.get("continuous_complete") and job.get("encoder_finished") and len(self.built[job["id"]]) == self.count(job):
                job["duration"] = sum(job["segment_lengths"])
                job["build_status"] = "complete"
            else:
                job["build_status"] = "queued"
                job["continuous_complete"] = False
                job["available_end"] = 0
                self.built[job["id"]] = set()

    @staticmethod
    def count(job):
        if job.get("continuous_complete") and job.get("segment_lengths"):
            return len(job["segment_lengths"])
        return PersistentProxyManager.count(job)

    def generation_dir(self, job):
        generation = job.get("generation", "")
        if not re.fullmatch(r"[a-f0-9]{32}", generation):
            return None
        return self.directory(job) / generation

    def _published(self, job):
        directory = self.generation_dir(job)
        if directory is None:
            return
        try:
            text = (directory / "encoder.m3u8").read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        # FFmpeg publishes the playlist atomically, after closing each TS file.
        lengths = [float(n) for n in re.findall(r"^#EXTINF:([\d.]+)", text, re.M)]
        names = re.findall(r"^segment_(\d+)\.ts$", text, re.M)
        if len(names) != len(lengths) or [int(n) for n in names] != list(range(len(names))):
            raise RuntimeError("Invalid continuous preview playlist")
        if any(not math.isfinite(n) or n <= 0 for n in lengths):
            raise RuntimeError("Invalid continuous preview duration")
        if any(int(n + .5) > SEGMENT_SECONDS for n in lengths):
            raise RuntimeError("Preview section exceeds the fixed playlist target duration")
        self.built[job["id"]] = set(range(len(names)))
        job["segment_lengths"] = lengths
        job["encoder_finished"] = "#EXT-X-ENDLIST" in text.splitlines()
        job["available_end"] = min(job["duration"], sum(lengths))

    def _continuous_view(self, job):
        view = super().view(job)
        complete = job.get("build_status") == "complete" and bool(job.get("continuous_complete"))
        growing = not complete
        view.update(
            continuous=True,
            growing=growing,
            delivery="event" if growing else "vod",
            playable=complete or (
                job.get("build_status") == "building"
                and job.get("available_end", 0) >= self.startup_lead_seconds
            ),
            switch_lead_seconds=self.startup_lead_seconds,
            available_end=job.get("available_end", 0),
            available_seconds=job.get("available_end", 0),
            url=f"/api/vod/playlist.m3u8?id={job['id']}&generation={job.get('generation', '')}"
                + ("&growing=true" if growing else ""),
        )
        return view

    def playlist(self, job, growing=False):
        complete = job.get("build_status") == "complete" and bool(job.get("continuous_complete"))
        lengths = job.get("segment_lengths", [])
        if not lengths or (not growing and not complete):
            raise HTTPException(503, "Preview is still building", headers={"Retry-After": "2"})
        # The growing URL remains EVENT through completion: append ENDLIST,
        # never change headers or force an existing player onto a new source.
        playlist_type = "EVENT" if growing else "VOD"
        target_duration = SEGMENT_SECONDS if growing else math.ceil(max(lengths))
        start = 0 if growing else job["resume_seconds"]
        lines = ["#EXTM3U", "#EXT-X-VERSION:6", f"#EXT-X-PLAYLIST-TYPE:{playlist_type}",
                 f"#EXT-X-TARGETDURATION:{target_duration}", "#EXT-X-MEDIA-SEQUENCE:0",
                 "#EXT-X-INDEPENDENT-SEGMENTS",
                 f"#EXT-X-START:TIME-OFFSET={start:.6f},PRECISE=YES"]
        for index, length in enumerate(lengths):
            lines += [f"#EXTINF:{length:.6f},",
                      f"segment/segment_{index:05d}.ts?id={job['id']}&generation={job['generation']}"]
        if complete:
            lines.append("#EXT-X-ENDLIST")
        return "\n".join([*lines, ""])

    def continuous_command(self, job, source, directory):
        before, after = pipeline_args(job["mode"], height=self.height)
        return [
            "ffmpeg", "-hide_banner", "-nostdin", "-y", "-loglevel", "error",
            "-progress", "pipe:1", "-nostats", "-filter_threads", str(THREADS),
            *before, "-i", str(source), "-map", "0:v:0", "-map", "0:a:0?", *after,
            "-c:a", "aac", "-b:a", f"{PROXY_AUDIO_KBPS}k", "-ac", "2", "-ar", "48000",
            "-af", "apad", "-shortest",
            "-t", str(job["duration"]), "-f", "hls", "-hls_time", str(SEGMENT_SECONDS),
            "-hls_playlist_type", "event", "-hls_flags", "independent_segments+temp_file",
            "-hls_segment_options", "mpegts_copyts=1", "-muxdelay", "0", "-muxpreload", "0",
            "-hls_segment_filename", str(directory / "segment_%05d.ts"),
            str(directory / "encoder.m3u8"),
        ]

    async def _encode(self, job, source, directory):
        process = await asyncio.create_subprocess_exec(
            *self.continuous_command(job, source, directory),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        key = (job["id"], -1)
        self.processes[key] = process
        errors = bytearray()

        async def read_errors():
            while chunk := await process.stderr.read(4096):
                errors.extend(chunk)
                del errors[:-6000]

        reader = asyncio.create_task(read_errors())
        last_progress = time.monotonic()
        last_frame = -1
        diag.event("Proxy", "ffmpeg started", video=job["path"], job=job["id"],
                   pid=process.pid, pipeline=job.get("pipeline"), generation=job.get("generation", "")[:8])
        try:
            while True:
                try:
                    line = await asyncio.wait_for(process.stdout.readline(), self.progress_timeout)
                except TimeoutError:
                    if job["id"] in self.suspended:
                        continue  # A paused encoder is expected to be silent.
                    raise
                last_progress = max(last_progress, self.resume_marks.get(job["id"], 0))
                if not line:
                    break
                if line.startswith(b"frame="):
                    frame = int(line.split(b"=", 1)[1])
                    if frame > last_frame:
                        last_frame = frame
                        last_progress = time.monotonic()
                if time.monotonic() - last_progress > self.progress_timeout:
                    raise TimeoutError("Continuous preview encoder stopped making progress")
                if line.startswith(b"progress="):
                    self._published(job)
            await asyncio.wait_for(process.wait(), self.progress_timeout)
            await reader
            self._published(job)
            diag.event("Proxy", "ffmpeg exited", video=job["path"], job=job["id"],
                       pid=process.pid, exit_code=process.returncode,
                       level=logging.WARNING if process.returncode else logging.INFO)
            if process.returncode:
                raise RuntimeError(errors.decode(errors="replace") or "Continuous preview encoder failed")
            if last_frame <= 0 or not job.get("encoder_finished") or not self.built[job["id"]]:
                raise RuntimeError("Encoder did not finish a playable preview")
            for index in self.built[job["id"]]:
                if (directory / f"segment_{index:05d}.ts").stat().st_size == 0:
                    raise RuntimeError("Encoder produced an empty preview section")
        except TimeoutError:
            raise RuntimeError(f"Continuous preview made no progress for {self.progress_timeout} seconds") from None
        finally:
            if process.returncode is None:
                try:
                    process.kill()  # SIGKILL also ends a SIGSTOPped process.
                except ProcessLookupError:
                    pass
                await process.wait()
                diag.event("Proxy", "ffmpeg stopped", video=job["path"], job=job["id"],
                           pid=process.pid, exit_code=process.returncode)
            self.suspended.discard(job["id"])
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
            self.processes.pop(key, None)

    async def _build(self, job):
        await self.prepare(job)
        # No worker slot is held: the scheduler guarantees one active encoder,
        # and a suspended job must not block probes for a newly selected video.
        source = await asyncio.to_thread(self.resolve, job["path"])
        if await asyncio.to_thread(self.signature, source) != job["signature"]:
            raise HTTPException(409, "Video changed; select it again")
        while True:
            old_directory = self.generation_dir(job)
            # Every retry/restart gets new URLs. No stream can accidentally
            # splice a restarted encoder's counters/timestamps into old TS.
            job.update(generation=uuid.uuid4().hex, available_end=0,
                       continuous_complete=False, encoder_finished=False,
                       segment_lengths=[], build_status="building")
            self.built[job["id"]] = set()
            directory = self.generation_dir(job)
            directory.mkdir(parents=True)
            self.save(job)
            if old_directory:
                await asyncio.to_thread(shutil.rmtree, old_directory, True)
            try:
                await self._encode(job, source, directory)
                break
            except RuntimeError as exc:
                fallback = self.fallback_mode(job["mode"], str(exc))
                if fallback is None:
                    raise
                diag.event("Proxy", "pipeline fallback", video=job["path"], job=job["id"],
                           from_mode=job["mode"], to_mode=fallback, reason=str(exc)[-200:])
                job.update(mode=fallback, pipeline=dict(PIPELINES)[fallback],
                           fallback_reason=str(exc)[-3000:])
        if await asyncio.to_thread(self.signature, source) != job["signature"]:
            raise HTTPException(409, "Video changed; select it again")
        job["continuous_complete"] = True
        job.setdefault("source_duration", job["duration"])
        job["duration"] = sum(job["segment_lengths"])
        job["available_end"] = job["duration"]
        job["resume_seconds"] = min(job["resume_seconds"], max(0, job["duration"] - .2))
        self._completed(job)
        self.save(job)

    async def segment(self, job, index, generation=None):
        # Container duration can round below the final encoded section. An
        # already-published section is authoritative even before finalization.
        if index < 0 or (index >= self.count(job) and index not in self.built[job["id"]]):
            raise HTTPException(404, "Segment not found")
        generation = generation or job.get("generation")
        deadline = asyncio.get_running_loop().time() + self.segment_wait_seconds
        while True:
            self.get(job["id"])
            if job["path"] in self.held or self.closing:
                raise HTTPException(409, "This proxy is being removed")
            if generation != job.get("generation") or self.generation_dir(job) is None:
                raise HTTPException(410, "Preview restarted; reconnect to the current preview")
            if index in self.built[job["id"]]:
                return FileResponse(self.generation_dir(job) / f"segment_{index:05d}.ts",
                                    media_type="video/mp2t",
                                    headers={"Cache-Control": "private, max-age=86400"})
            if job.get("build_status") == "retrying" or asyncio.get_running_loop().time() >= deadline:
                raise HTTPException(503, "Preview is still building", headers={"Retry-After": "2"})
            await asyncio.sleep(.25)


    # ------------------------------------------------------------ scheduler
    async def enqueue(self, path, requested=0):
        known = {j["id"] for j in self.jobs.values()}
        job = await super().enqueue(path, requested)
        if job["id"] in known:
            diag.event("Proxy", "duplicate request uses existing job", video=path, job=job["id"],
                       state=job.get("build_status"), coalesce=("dup", job["id"]))
        else:
            diag.event("Proxy", "queued", video=path, job=job["id"],
                       position=self.queue_position(job))
        return job

    async def start(self, path, requested):
        job = await self.enqueue(path, requested)
        self.set_foreground(job)
        await self.prepare(job)
        return self.view(job)

    def set_foreground(self, job):
        previous, self.foreground_id = self.foreground_id, job["id"]
        if job.get("build_status") == "retrying":
            # An explicit selection is a user retry; do not wait 60 seconds.
            job.update(build_status="queued", retry_after=0)
        if previous != job["id"]:
            diag.event("Proxy", "selected video receives priority", video=job["path"], job=job["id"],
                       priority="foreground", state=job.get("build_status"),
                       position=self.queue_position(job))
        self.wake.set()

    def _eligible(self, job):
        return (job.get("build_status") != "complete" and not job.get("deleting")
                and job["path"] not in self.held and job["expires_at"] > self.clock()
                and job.get("retry_after", 0) <= self.clock())

    def ordered(self):
        """Scheduling order: foreground, suspended (has progress), then FIFO."""
        def key(job):
            return (job["id"] != self.foreground_id, job["id"] not in self.suspended,
                    job["created_at"])
        return sorted((j for j in self.jobs.values() if j.get("build_status") != "complete"),
                      key=key)

    def queue_position(self, job):
        order = [j["id"] for j in self.ordered()]
        return order.index(job["id"]) + 1 if job["id"] in order else 0

    def active_id(self):
        return next((i for i in self.running if i not in self.suspended), None)

    def queue_snapshot(self):
        jobs = []
        for position, job in enumerate(self.ordered(), start=1):
            jobs.append(dict(id=job["id"], path=job["path"], state=job.get("build_status"),
                             position=position, foreground=job["id"] == self.foreground_id,
                             suspended=job["id"] in self.suspended,
                             available_end=job.get("available_end", 0),
                             duration=job.get("duration", 0), error=job.get("error", "")))
        complete = sum(1 for j in self.jobs.values() if j.get("build_status") == "complete")
        return dict(active=self.active_id(), foreground=self.foreground_id,
                    pause_mode=self.pause_mode, max_suspended=self.max_suspended,
                    suspended=len(self.suspended), complete=complete, jobs=jobs)

    def process_counts(self):
        return dict(proxy_active=1 if self.active_id() else 0,
                    proxy_suspended=len(self.suspended))

    def _process(self, job_id):
        process = self.processes.get((job_id, -1))
        return process if process is not None and process.returncode is None else None

    def _progress(self, job):
        duration = job.get("duration") or 0
        return round(100 * job.get("available_end", 0) / duration, 1) if duration else 0

    async def _defer(self, job, reason):
        task = self.running.get(job["id"])
        self.deferred.add(job["id"])
        self.suspended.discard(job["id"])
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.running.pop(job["id"], None)
        if job["id"] in self.jobs and job.get("build_status") != "complete":
            job.update(build_status="queued")
            self._save_quietly(job)
        diag.event("Proxy", "generation deferred", video=job["path"], job=job["id"],
                   reason=reason, progress_pct=self._progress(job),
                   note="partial generation is rebuilt from 00:00 when it resumes")

    async def _pause(self, job, reason):
        process = self._process(job["id"])
        if self.pause_mode != "suspend" or process is None:
            await self._defer(job, reason + ("" if process else "; encoder not started yet"))
            return
        while len(self.suspended) >= self.max_suspended and self.suspended:
            victim = min((self.jobs[i] for i in self.suspended if i in self.jobs),
                         key=lambda j: j.get("available_end", 0), default=None)
            if victim is None:
                break
            await self._defer(victim, "suspended-proxy limit reached")
        if self.max_suspended == 0:
            await self._defer(job, reason + "; suspension disabled")
            return
        try:
            suspend_process(process.pid)
        except ProcessLookupError:
            return
        self.suspended.add(job["id"])
        job["build_status"] = "paused"
        timing = self.timing.setdefault(job["id"], {})
        timing["paused_at"] = time.monotonic()
        self._save_quietly(job)
        diag.event("Proxy", "generation paused", video=job["path"], job=job["id"], reason=reason,
                   progress_pct=self._progress(job), pid=process.pid)

    def _resume(self, job, reason):
        process = self._process(job["id"])
        if process is None:
            self.suspended.discard(job["id"])
            return
        try:
            resume_process(process.pid)
        except ProcessLookupError:
            pass
        self.suspended.discard(job["id"])
        self.resume_marks[job["id"]] = time.monotonic()
        timing = self.timing.setdefault(job["id"], {})
        paused = time.monotonic() - timing.pop("paused_at", time.monotonic())
        timing["paused_total"] = timing.get("paused_total", 0) + paused
        job["build_status"] = "building"
        self._save_quietly(job)
        diag.event("Proxy", "generation resumed", video=job["path"], job=job["id"], reason=reason,
                   paused_s=round(paused, 2), progress_pct=self._progress(job))

    def _save_quietly(self, job):
        try:
            self.save(job)
        except OSError:
            log.warning("Could not persist proxy state", exc_info=True)

    def _launch(self, job):
        self.timing[job["id"]] = {"started": time.monotonic(), "paused_total": 0}
        self.deferred.discard(job["id"])
        task = asyncio.create_task(self._build(job))
        self.running[job["id"]] = task
        diag.event("Proxy", "generation started", video=job["path"], job=job["id"],
                   priority="foreground" if job["id"] == self.foreground_id else "background",
                   position=self.queue_position(job))

    def _finished(self, job_id, task):
        self.running.pop(job_id, None)
        self.suspended.discard(job_id)
        self.resume_marks.pop(job_id, None)
        job = self.jobs.get(job_id)
        timing = self.timing.pop(job_id, {})
        wall = time.monotonic() - timing.get("started", time.monotonic())
        if task.cancelled():
            if job_id in self.deferred:
                self.deferred.discard(job_id)
            return
        error = task.exception()
        if job is None:
            return
        if error is None:
            diag.event("Proxy", "generation complete", video=job["path"], job=job_id,
                       duration_s=round(wall, 2),
                       active_s=round(wall - timing.get("paused_total", 0), 2),
                       paused_s=round(timing.get("paused_total", 0), 2),
                       media_s=round(job.get("duration", 0), 2), pipeline=job.get("pipeline"))
            return
        cause = error.__cause__ or error
        job.update(
            build_status="retrying",
            retry_after=self.clock() + 60,
            error=("FFmpeg timed out after 45 seconds"
                   if isinstance(error.__cause__, asyncio.TimeoutError)
                   else str(getattr(cause, "detail", cause)).strip()
                   or "FFmpeg produced no preview data"),
        )
        self._save_quietly(job)
        diag.event("Proxy", "generation failed; will retry in 60 s", video=job["path"], job=job_id,
                   error=job["error"][-300:], duration_s=round(wall, 2),
                   storage=storage_error(cause) if isinstance(cause, OSError) else None,
                   level=logging.WARNING)
        log.warning(f"{self.height}p build will retry %s: %s", job["path"], job["error"])

    async def schedule_once(self):
        """One scheduling decision. Returns the job that should be encoding."""
        for job_id, task in list(self.running.items()):
            if task.done():
                self._finished(job_id, task)
        active_id = self.active_id()
        active = self.jobs.get(active_id) if active_id else None
        foreground = self.jobs.get(self.foreground_id) if self.foreground_id else None
        if foreground is not None and not self._eligible(foreground):
            foreground = None
        if active is not None:
            if foreground is None or foreground["id"] == active["id"]:
                return active
            await self._pause(active, "current video changed")
        candidates = [j for j in self.ordered() if self._eligible(j)]
        if not candidates:
            return None
        job = candidates[0]
        if job["id"] in self.suspended:
            self._resume(job, "selected video" if job is foreground else "higher-priority work finished")
        elif job["id"] not in self.running:
            self._launch(job)
        return job

    @property
    def build_id(self):
        return self.active_id()

    @build_id.setter
    def build_id(self, value):
        pass  # Compatibility with the base initializer; derived from running.

    @property
    def build_task(self):
        active = self.active_id()
        return self.running.get(active) if active else None

    @build_task.setter
    def build_task(self, value):
        pass

    async def _background(self):
        try:
            while not self.closing:
                self.wake.clear()
                await self.schedule_once()
                waiters = [asyncio.create_task(self.wake.wait()), *self.running.values()]
                try:
                    await asyncio.wait(waiters, timeout=10, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    waiters[0].cancel()
        finally:
            for task in list(self.running.values()):
                task.cancel()
            await asyncio.gather(*self.running.values(), return_exceptions=True)

    async def stop(self, job_id):
        task = self.running.get(job_id)
        if task:
            self.deferred.add(job_id)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.running.pop(job_id, None)
        self.suspended.discard(job_id)
        task = self.preparations.get(job_id)
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await VodProxyManager.stop(self, job_id)
        if self.foreground_id == job_id and job_id not in self.jobs:
            self.foreground_id = None

    def view(self, job):
        view = self._continuous_view(job)
        view.update(queue_position=self.queue_position(job),
                    foreground=job["id"] == self.foreground_id,
                    paused=job["id"] in self.suspended)
        if job.get("build_status") == "paused":
            view["message"] = f"{self.height}p proxy paused at {view.get('progress', 0)}% — another video has priority"
        elif job.get("build_status") == "queued" and view["queue_position"] > 1:
            view["message"] = f"{self.height}p proxy queued (position {view['queue_position']})"
        return view

    async def delete_path(self, path):
        await super().delete_path(path)
        await self.legacy.delete_path(path)

    async def reap_once(self):
        await super().reap_once()
        await self.legacy.reap_once()

    async def close(self):
        await super().close()
        await self.legacy.close()

    def router(self):
        router = APIRouter()

        @router.get("/api/vod/status")
        async def status(id: str):
            return self.view(self.get(id))

        @router.get("/api/proxy/queue")
        async def queue():
            return self.queue_snapshot()

        @router.get("/api/vod/playlist.m3u8")
        async def playlist(id: str, generation: str, growing: bool = False):
            job = self.get(id)
            if generation != job.get("generation"):
                raise HTTPException(410, "Preview restarted; reconnect")
            return Response(self.playlist(job, growing), media_type="application/vnd.apple.mpegurl",
                            headers={"Cache-Control": "no-store"})

        @router.get("/api/vod/segment/{name}")
        async def segment(name: str, id: str, generation: str):
            if not re.fullmatch(r"segment_\d{5,8}\.ts", name):
                raise HTTPException(400, "Invalid segment name")
            return await self.segment(self.get(id), int(name[8:-3]), generation)

        return router
