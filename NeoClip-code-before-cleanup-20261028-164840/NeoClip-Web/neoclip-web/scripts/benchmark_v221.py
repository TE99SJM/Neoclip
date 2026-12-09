"""Compare proxy priority and render independence between two NeoClip servers.

Usage:
  python scripts/benchmark_v221.py --url http://127.0.0.1:8001 --a "Folder/long.mp4" --b "Folder/other.mp4" [--render]

The script only reads status and selects videos, except with --render, which
adds ONE clip (first 20 s of video A), renders it, then removes nothing else.
Use it against the TEST server only. It prints a JSON summary.
"""
import argparse
import json
import subprocess
import time
import urllib.error
import urllib.request


def call(base, method, path, body=None, stats=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"} if data else {})
    start = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            payload = json.loads(response.read() or b"{}")
            ok = True
    except urllib.error.HTTPError as error:
        payload, ok = {"status_code": error.code, "detail": error.read().decode(errors="replace")}, False
    elapsed = (time.monotonic() - start) * 1000
    if stats is not None:
        stats["requests"] += 1
        stats["errors"] += 0 if ok else 1
        stats["max_ms"] = max(stats["max_ms"], elapsed)
        stats["total_ms"] += elapsed
    return payload


def ffmpeg_count():
    try:
        return len(subprocess.run(["pgrep", "-x", "ffmpeg"], capture_output=True, text=True).stdout.split())
    except OSError:
        return -1


def proxy(base, job_id, stats):
    return call(base, "GET", f"/api/vod/status?id={job_id}", stats=stats)


def run(base, a, b, render, timeout):
    stats = {"requests": 0, "errors": 0, "max_ms": 0, "total_ms": 0}
    result = {"url": base, "build": call(base, "GET", "/api/status").get("build")}
    peak = 0
    t0 = time.monotonic()
    a_job = call(base, "POST", "/api/source", {"path": a}, stats)["proxy"]
    time.sleep(3)
    t1 = time.monotonic()
    b_job = call(base, "POST", "/api/source", {"path": b}, stats)["proxy"]
    b_playable = b_complete = a_complete = None
    a_paused_seen = False
    while time.monotonic() - t0 < timeout:
        peak = max(peak, ffmpeg_count())
        bs = proxy(base, b_job["id"], stats)
        as_ = proxy(base, a_job["id"], stats)
        a_paused_seen |= as_.get("build_status") == "paused"
        now = time.monotonic()
        if b_playable is None and bs.get("playable"):
            b_playable = now - t1
        if b_complete is None and bs.get("build_status") == "complete":
            b_complete = now - t1
        if a_complete is None and as_.get("build_status") == "complete":
            a_complete = now - t0
        if b_complete is not None and a_complete is not None:
            break
        time.sleep(.25)
    result.update(b_playable_s=b_playable and round(b_playable, 2),
                  b_complete_s=b_complete and round(b_complete, 2),
                  a_complete_s=a_complete and round(a_complete, 2),
                  a_paused_observed=a_paused_seen, ffmpeg_peak=peak)
    if render:
        call(base, "POST", "/api/clips", {"path": a, "name": "bench", "start_s": 0, "end_s": 20}, stats)
        start = time.monotonic()
        started = call(base, "POST", "/api/render", {"path": a, "mode": "individual", "prefix": "bench"}, stats)
        time.sleep(1)
        job = call(base, "GET", "/api/render/status", stats=stats).get("job_id")
        for path in (b, a, b):
            call(base, "POST", "/api/source", {"path": path}, stats)
            time.sleep(.5)
        final = {}
        while time.monotonic() - start < timeout:
            final = call(base, "GET", "/api/render/status", stats=stats)
            if final.get("status") in {"done", "error", "cancelled"} and not final.get("active"):
                break
            time.sleep(.5)
        result.update(render_started=started, render_status=final.get("status"),
                      render_message=final.get("message"), render_s=round(time.monotonic() - start, 2),
                      render_same_job=final.get("job_id", job) == job)
    stats["avg_ms"] = round(stats["total_ms"] / max(stats["requests"], 1), 1)
    stats["max_ms"] = round(stats["max_ms"], 1)
    del stats["total_ms"]
    result["http"] = stats
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--a", required=True, help="long video already selected first")
    parser.add_argument("--b", required=True, help="video selected while A builds")
    parser.add_argument("--render", action="store_true")
    parser.add_argument("--timeout", type=float, default=600)
    args = parser.parse_args()
    print(json.dumps(run(args.url.rstrip("/"), args.a, args.b, args.render, args.timeout), indent=2))
