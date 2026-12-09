"""Bounded, in-memory browser events for diagnosing native player behavior.

V2.2.1 adds optional buffering/frame/timing fields and forwards the events that
matter for troubleshooting (stalls, errors, seeks, first frame) to the shared
diagnostic log. Browsers do not expose audio underruns directly, so audio
interruptions are only ever reported as *inferred* from video stalls.
"""
import time
from collections import deque

from fastapi import APIRouter
from pydantic import BaseModel, Field

from .diagnostics import diag

FORWARDED = {
    "waiting": "playback waiting for data",
    "stalled": "browser reports network stall",
    "stall-end": "playback resumed after stall",
    "error": "media element error",
    "seek-complete": "seek complete",
    "first-frame": "first frame shown",
    "selection": "video selected in browser",
    "proxy-attach": "player attached to proxy",
    "dropped-frames": "dropped frames increased",
    "http-error": "browser request failed",
}


class PlayerEvent(BaseModel):
    event: str = Field(max_length=48)
    at: float = Field(ge=0, allow_inf_nan=False)
    media_time: float = Field(ge=0, allow_inf_nan=False)
    paused: bool
    ready_state: int = Field(ge=0, le=4)
    network_state: int = Field(ge=0, le=3)
    hidden: bool
    proxy_id: str = Field(default="", max_length=64)
    detail: str = Field(default="", max_length=160)
    source: str = Field(default="", max_length=512)
    buffered_ahead: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    buffered: str = Field(default="", max_length=200)
    dropped_frames: int | None = Field(default=None, ge=0)
    total_frames: int | None = Field(default=None, ge=0)
    elapsed_ms: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class PlayerTrace(BaseModel):
    client_id: str = Field(min_length=1, max_length=64)
    events: list[PlayerEvent] = Field(max_length=32)


def forward(client_id, event):
    message = FORWARDED.get(event.event)
    if message is None:
        return
    fields = {"client": client_id[:8], "t": round(event.media_time, 2),
              "readyState": event.ready_state}
    if event.buffered_ahead is not None:
        fields["buffered_ahead_s"] = round(event.buffered_ahead, 2)
    if event.elapsed_ms is not None:
        fields["duration_ms"] = round(event.elapsed_ms)
    if event.dropped_frames is not None:
        fields["dropped"] = event.dropped_frames
    if event.detail:
        fields["detail"] = event.detail
    if event.event == "stall-end" and (event.elapsed_ms or 0) >= 250:
        # Video and audio share one media element; a stall pauses both.
        fields["audio"] = "inferred interruption (browser exposes no audio underrun events)"
    noisy = event.event in {"waiting", "stalled", "dropped-frames"}
    diag.event("Player", message, video=event.source or None,
               coalesce=(client_id, event.event) if noisy else None, **fields)


def player_diagnostics_router(build):
    router = APIRouter()
    events = deque(maxlen=400)

    @router.post("/api/player/diagnostics")
    async def record_player_events(trace: PlayerTrace):
        received_at = time.time()
        for event in trace.events:
            events.append({"client_id": trace.client_id, "received_at": received_at,
                           **event.model_dump()})
            forward(trace.client_id, event)
        return {"accepted": len(trace.events)}

    @router.get("/api/player/diagnostics")
    async def get_player_events():
        return {"build": build, "events": list(events)}

    return router
