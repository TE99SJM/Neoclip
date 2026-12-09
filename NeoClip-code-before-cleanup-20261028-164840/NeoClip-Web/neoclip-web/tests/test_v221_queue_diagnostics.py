"""V2.2.1 NC-221-04/06: shared-queue edit merging and diagnostic logging."""

import asyncio
import importlib
import json
import logging

import httpx

from app.diagnostics import DiagnosticLog, diag, resource_sample
from app.queue_store import QueueStore


def store(path, state):
    s = QueueStore(path, state)
    s.refresh(startup=True)
    return s


def test_edit_merges_in_place_without_losing_other_writers(tmp_path):
    path = tmp_path / 'queue.json'
    path.write_text(json.dumps({'queues': {'v.mp4': [
        {'id': 'a', 'name': 'A', 'start_s': 1, 'end_s': 2},
        {'id': 'b', 'name': 'B', 'start_s': 3, 'end_s': 4},
        {'id': 'c', 'name': 'C', 'start_s': 5, 'end_s': 6}]}, 'source_path': 'v.mp4'}))
    test_state, prod_state = {}, {}
    test, prod = store(path, test_state), store(path, prod_state)
    # The other app (production) adds a clip and removes C meanwhile.
    prod_state['queues']['v.mp4'].append({'id': 'd', 'name': 'D', 'start_s': 7, 'end_s': 8})
    prod_state['queues']['v.mp4'] = [c for c in prod_state['queues']['v.mp4'] if c['id'] != 'c']
    prod.save()
    # This app edits B (stale view) and C (removed elsewhere).
    test_state['queues']['v.mp4'][1].update(name='B2', start_s=3.5)
    test_state['queues']['v.mp4'][2].update(name='C2')
    test.save()
    saved = json.loads(path.read_text())['queues']['v.mp4']
    assert [c['id'] for c in saved] == ['a', 'b', 'd'], 'position kept, removal not undone'
    assert saved[1] == {'id': 'b', 'name': 'B2', 'start_s': 3.5, 'end_s': 4}
    # An unrelated save by the other writer does not revert the edit.
    prod.refresh()
    prod.save()
    assert json.loads(path.read_text())['queues']['v.mp4'][1]['name'] == 'B2'


def test_diagnostic_format_coalescing_and_bounds(caplog):
    clock = [1000.0]
    log = DiagnosticLog(size=5, clock=lambda: clock[0])
    with caplog.at_level(logging.INFO, logger='neoclip.diag'):
        entry = log.event('Proxy', 'generation paused', video='Games/Video A.mp4', job='abc',
                          reason='current video changed')
    assert entry['line'] == '[Proxy] Video A.mp4 — generation paused; reason=current video changed job=abc'
    for _ in range(50):
        log.event('Player', 'playback waiting for data', coalesce='x')
    assert sum(e['subsystem'] == 'Player' for e in log.since()) == 1, 'repeats are coalesced'
    clock[0] += 11
    repeated = log.event('Player', 'playback waiting for data', coalesce='x')
    assert repeated['fields']['repeated'] == 49
    for i in range(20):
        log.event('Render', f'e{i}')
    assert len(log.events) == 5, 'ring buffer is bounded'


def test_resource_sample_reports_system_state(tmp_path):
    sample = asyncio.run(resource_sample({'data': tmp_path}, {'render_active': 0}))
    assert sample['mem_total_mb'] > 0 and 'app_rss_mb' in sample and 'ffmpeg_processes' in sample
    assert 'data_free_gb' in sample and sample['render_active'] == 0
    # GPU fields appear only when nvidia-smi exists (not in this sandbox).


def test_player_events_are_forwarded_and_endpoints_work(tmp_path, monkeypatch):
    monkeypatch.setenv('DATA_ROOT', str(tmp_path))
    monkeypatch.setenv('MEDIA_ROOT', str(tmp_path))
    monkeypatch.setenv('EXPORT_ROOT', str(tmp_path / 'exports'))
    main = importlib.import_module('app.main')

    async def run():
        mark = diag.sequence
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://t') as client:
            base = dict(at=1, media_time=12.5, paused=False, ready_state=2, network_state=2, hidden=False,
                        source='Game/clip.mp4')
            body = {'client_id': 'abcdef123456', 'events': [
                {**base, 'event': 'waiting', 'buffered_ahead': 0.1, 'buffered': '0.0-12.6'},
                {**base, 'event': 'stall-end', 'elapsed_ms': 1800, 'buffered_ahead': 4.2},
                {**base, 'event': 'seek-complete', 'elapsed_ms': 420},
                {**base, 'event': 'first-frame', 'elapsed_ms': 950, 'dropped_frames': 0, 'total_frames': 10},
                {**base, 'event': 'timeupdate'},
            ]}
            r = await client.post('/api/player/diagnostics', json=body)
            assert r.json() == {'accepted': 5}
            # Old V2.2 clients without the new fields are still accepted.
            old = {'client_id': 'x', 'events': [{k: v for k, v in base.items() if k != 'source'} | {'event': 'play'}]}
            assert (await client.post('/api/player/diagnostics', json=old)).status_code == 200
            events = (await client.get('/api/diagnostics/events', params={'since': mark, 'subsystem': 'Player'})).json()
            lines = [e['line'] for e in events['events']]
            assert events['build'] == '2.2.1'
            assert any(line.startswith('[Player] clip.mp4 — playback waiting for data') and 'buffered_ahead_s=0.1' in line for line in lines)
            stall = next(line for line in lines if 'resumed after stall' in line)
            assert 'duration_ms=1800' in stall and 'inferred interruption' in stall
            assert any('seek complete' in line and 'duration_ms=420' in line for line in lines)
            assert any('first frame shown' in line for line in lines)
            assert not any('timeupdate' in line for line in lines), 'routine events are not forwarded'
            resources = (await client.get('/api/diagnostics/resources')).json()
            assert resources['mem_total_mb'] > 0 and 'proxy_active' in resources and 'render_active' in resources
            queue = (await client.get('/api/proxy/queue')).json()
            assert {'active', 'foreground', 'jobs', 'pause_mode'} <= set(queue)
            status = (await client.get('/api/status')).json()
            assert status['build'] == '2.2.1'
    asyncio.run(run())
