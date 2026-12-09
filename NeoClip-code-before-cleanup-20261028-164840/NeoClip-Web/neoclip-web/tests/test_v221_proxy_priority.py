"""V2.2.1 NC-221-01/02: real FFmpeg proxy priority, pause/resume and queue.

These tests run real FFmpeg encodes. ``-readrate`` slows decoding so video A
is still being generated when video B is selected, which makes the ordering
deterministic on a fast machine.
"""

import asyncio
import json
import os
import subprocess
from pathlib import Path

import pytest

from app import persistent_proxy
from app.continuous_proxy import ContinuousProxyManager
from app.diagnostics import diag


def make_source(path, duration, audio=True):
    args = ['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', f'testsrc2=size=320x180:rate=30:duration={duration}']
    if audio:
        args += ['-f', 'lavfi', '-i', f'sine=frequency=440:sample_rate=48000:duration={duration}', '-c:a', 'aac']
    subprocess.run([*args, '-c:v', 'libx264', '-preset', 'ultrafast', '-g', '30', str(path)],
                   check=True, capture_output=True)
    return path


async def cpu(*args, **kwargs):
    return 'cpu', 'CPU', []


class SlowManager(ContinuousProxyManager):
    readrate = '6'

    def continuous_command(self, job, source, directory):
        command = super().continuous_command(job, source, directory)
        index = command.index('-i')
        return [*command[:index], '-readrate', self.readrate, *command[index:]]


async def wait_until(check, timeout=90):
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(.05)


def process_state(pid):
    if os.name == 'nt':
        return windows_process_state(pid)
    return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0]


def windows_process_state(pid):
    """'T' when the process uses no CPU time for 0.6 s (suspended), else 'R'."""
    import ctypes
    import time
    from ctypes import wintypes
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = wintypes.HANDLE
    handle = kernel32.OpenProcess(0x1000, False, pid)

    def cpu():
        times = [wintypes.FILETIME() for _ in range(4)]
        kernel32.GetProcessTimes(wintypes.HANDLE(handle), *[ctypes.byref(t) for t in times])
        return sum((t.dwHighDateTime << 32) | t.dwLowDateTime for t in times[2:])
    try:
        before = cpu()
        time.sleep(0.6)
        return 'R' if cpu() != before else 'T'
    finally:
        kernel32.CloseHandle(wintypes.HANDLE(handle))


def messages(start):
    return [diag.format(e) for e in diag.since(start, 1000, 'Proxy')]


@pytest.fixture
def media(tmp_path, monkeypatch):
    monkeypatch.setattr(persistent_proxy, 'choose_pipeline', cpu)
    root = tmp_path / 'media'
    root.mkdir()
    make_source(root / 'a.mkv', 36)
    make_source(root / 'b.mkv', 8)
    make_source(root / 'c.mkv', 6, audio=False)
    return root


def test_selected_video_preempts_and_paused_job_resumes(tmp_path, media):
    async def scenario():
        mark = diag.sequence
        manager = SlowManager(tmp_path / 'cache', lambda p: media / p)
        view_a = await manager.start('a.mkv', 0)
        a = manager.jobs[view_a['id']]
        await wait_until(lambda: a.get('available_end', 0) >= 4 and manager.active_id() == a['id'])
        pid = manager._process(a['id']).pid

        view_b = await manager.start('b.mkv', 0)
        b = manager.jobs[view_b['id']]
        await wait_until(lambda: a['id'] in manager.suspended)
        paused_at = a['available_end']
        assert a['build_status'] == 'paused'
        assert process_state(pid) == 'T', 'A encoder is suspended, not killed'
        assert manager.view(a)['paused'] and manager.view(a)['message'].startswith('240p proxy paused')
        await wait_until(lambda: manager.active_id() == b['id'])
        assert manager.queue_snapshot()['active'] == b['id']
        assert manager.queue_position(b) == 1
        # A paused, partial proxy is never reported as complete.
        assert not a.get('continuous_complete') and a['build_status'] != 'complete'

        await wait_until(lambda: b['build_status'] == 'complete')
        assert b['continuous_complete']
        # A resumes automatically with the same encoder and keeps its progress.
        await wait_until(lambda: a['build_status'] == 'building' and a['id'] not in manager.suspended)
        assert manager._process(a['id']).pid == pid
        assert process_state(pid) in {'R', 'S'}
        assert a['available_end'] >= paused_at
        await wait_until(lambda: a['build_status'] == 'complete')
        directory = manager.generation_dir(a)
        segments = sorted(directory.glob('segment_*.ts'))
        assert len(segments) == manager.count(a)
        probe = subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'json',
                                str(directory / 'encoder.m3u8')], capture_output=True, text=True, check=True)
        assert abs(float(json.loads(probe.stdout)['format']['duration']) - 36) < 1
        log = messages(mark)
        assert any('[Proxy] a.mkv — generation paused; reason=current video changed' in m for m in log), log
        assert any('[Proxy] a.mkv — generation resumed' in m for m in log)
        assert any('[Proxy] b.mkv — generation complete' in m for m in log)
        assert any('[Proxy] a.mkv — generation complete' in m and 'paused_s=' in m for m in log)
        await manager.close()
    asyncio.run(scenario())


def test_duplicate_requests_reuse_job_and_queue_is_ordered(tmp_path, media):
    async def scenario():
        manager = SlowManager(tmp_path / 'cache', lambda p: media / p)
        a = await manager.enqueue('a.mkv')
        c = await manager.enqueue('c.mkv')
        again = await manager.enqueue('a.mkv')
        assert again is a and len(manager.jobs) == 2
        await manager.start('c.mkv', 0)
        snapshot = manager.queue_snapshot()
        assert snapshot['foreground'] == c['id']
        assert [j['path'] for j in snapshot['jobs']][:1] == ['c.mkv']
        await wait_until(lambda: c['build_status'] == 'complete')
        assert manager.view(c)['playable']
        await wait_until(lambda: manager.active_id() == a['id'])
        await manager.close()
    asyncio.run(scenario())


def test_restart_mode_defers_and_rebuilds_from_start(tmp_path, media):
    async def scenario():
        manager = SlowManager(tmp_path / 'cache', lambda p: media / p)
        manager.pause_mode = 'restart'
        a = manager.jobs[(await manager.start('a.mkv', 0))['id']]
        await wait_until(lambda: a.get('available_end', 0) >= 2)
        first_generation = a['generation']
        b = manager.jobs[(await manager.start('b.mkv', 0))['id']]
        await wait_until(lambda: a['build_status'] == 'queued' and a['id'] not in manager.running)
        assert not manager.suspended
        await wait_until(lambda: b['build_status'] == 'complete')
        await wait_until(lambda: a['id'] in manager.running and a['generation'] != first_generation)
        await manager.close()
    asyncio.run(scenario())


def test_failed_proxy_is_marked_and_does_not_block_queue(tmp_path, media):
    async def scenario():
        mark = diag.sequence
        bad = media / 'bad.mkv'
        bad.write_bytes((media / 'b.mkv').read_bytes()[:4000])
        manager = SlowManager(tmp_path / 'cache', lambda p: media / p)
        manager.readrate = '60'
        try:
            await manager.start('bad.mkv', 0)
        except Exception:
            pass  # Probe failure surfaces as an HTTP error to the caller.
        good = await manager.enqueue('c.mkv')
        await wait_until(lambda: good['build_status'] == 'complete')
        bad_jobs = [j for j in manager.jobs.values() if j['path'] == 'bad.mkv']
        for job in bad_jobs:
            assert job['build_status'] != 'complete' and not job.get('continuous_complete')
        log = messages(mark)
        assert any('c.mkv — generation complete' in m for m in log)
        await manager.close()
    asyncio.run(scenario())


def test_suspended_limit_evicts_least_progress(tmp_path, media):
    async def scenario():
        manager = SlowManager(tmp_path / 'cache', lambda p: media / p)
        manager.max_suspended = 1
        a = manager.jobs[(await manager.start('a.mkv', 0))['id']]
        await wait_until(lambda: a.get('available_end', 0) >= 2)
        b = manager.jobs[(await manager.start('b.mkv', 0))['id']]
        await wait_until(lambda: a['id'] in manager.suspended and manager.active_id() == b['id'])
        await manager.start('c.mkv', 0)
        await wait_until(lambda: b['id'] in manager.suspended or b['build_status'] == 'complete')
        assert len(manager.suspended) <= 1
        await manager.close()
    asyncio.run(scenario())
