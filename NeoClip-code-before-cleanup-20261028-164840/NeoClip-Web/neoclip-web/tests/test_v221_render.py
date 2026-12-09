"""V2.2.1 NC-221-03/05/06: render independence, audio-only output, clip edits.

Real FFmpeg renders through the HTTP API; outputs are checked with ffprobe.
"""

import asyncio
import importlib
import json
import subprocess

import httpx
import pytest

from app.diagnostics import diag


def make_source(path, duration, audio=True, size='320x180'):
    args = ['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', f'testsrc2=size={size}:rate=30:duration={duration}']
    if audio:
        args += ['-f', 'lavfi', '-i', f'sine=frequency=440:sample_rate=48000:duration={duration}', '-c:a', 'aac']
    subprocess.run([*args, '-c:v', 'libx264', '-preset', 'ultrafast', '-g', '30', str(path)],
                   check=True, capture_output=True)


def probe(path):
    out = subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(path)],
                         check=True, capture_output=True, text=True).stdout
    return json.loads(out)


def mean_luma(path):
    out = subprocess.run(['ffmpeg', '-v', 'info', '-i', str(path), '-vf', 'signalstats,metadata=print:key=lavfi.signalstats.YAVG',
                          '-an', '-f', 'null', '-'], capture_output=True, text=True).stderr
    values = [float(line.split('=')[1]) for line in out.splitlines() if 'YAVG=' in line]
    return max(values), len(values)


async def cpu(*args, **kwargs):
    return 'cpu', 'CPU', []


@pytest.fixture
def app_env(tmp_path, monkeypatch):
    media, data, exports = tmp_path / 'media', tmp_path / 'data', tmp_path / 'exports'
    for d in (media, data, exports):
        d.mkdir()
    monkeypatch.setenv('MEDIA_ROOT', str(media))
    monkeypatch.setenv('DATA_ROOT', str(data))
    monkeypatch.setenv('EXPORT_ROOT', str(exports))
    main = importlib.import_module('app.main')
    monkeypatch.setattr(main, 'MEDIA_ROOT', media)
    monkeypatch.setattr(main, 'DATA_ROOT', data)
    monkeypatch.setattr(main, 'EXPORT_ROOT', exports)
    monkeypatch.setattr(main, 'QUEUE_FILE', data / 'queue.json')
    monkeypatch.setattr(main, 'choose_pipeline', cpu)
    manager = type(main.proxies)(data / 'proxies', main.resolve_media_path)
    monkeypatch.setattr(main, 'proxies', manager)
    if main.native_proxies is not main.proxies:
        monkeypatch.setattr(main, 'native_proxies', type(main.native_proxies)(data / 'native', main.resolve_media_path))
    monkeypatch.setattr(main, 'media_change_lock', asyncio.Lock())
    monkeypatch.setattr(main, 'deleting_paths', set())
    monkeypatch.setattr(main, 'render_task', None)
    monkeypatch.setattr(main, 'current_render', None)
    monkeypatch.setattr(main, 'render_queue', [])
    monkeypatch.setattr(main, 'render_state', {'status': 'idle', 'progress': 0, 'message': 'Idle', 'clip_ids': []})
    monkeypatch.setattr(main, 'state', {'source_path': '', 'queues': {}, 'editor_sessions': {}})
    monkeypatch.setattr(main, '_queue_store', None)
    make_source(media / 'game.mp4', 30)
    make_source(media / 'other.mp4', 12)
    make_source(media / 'silent.mp4', 6, audio=False)
    return main, media, exports


async def wait_render(client, main, timeout=120):
    async with asyncio.timeout(timeout):
        while True:
            status = (await client.get('/api/render/status')).json()
            if not status['active'] and not status['queued'] and status['status'] in {'done', 'error', 'cancelled'}:
                return status
            await asyncio.sleep(.1)


def client_for(main):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://test')


def test_audio_only_clip_renders_black_h264_with_aac(app_env):
    main, media, exports = app_env

    async def run():
        async with client_for(main) as client:
            r = await client.post('/api/clips', json={'path': 'game.mp4', 'name': 'Call', 'start_s': 4, 'end_s': 9.5, 'audio_only': True})
            assert r.status_code == 200, r.text
            clip = r.json()['clips'][0]
            assert clip['audio_only'] is True
            r = await client.post('/api/render', json={'path': 'game.mp4', 'mode': 'individual', 'prefix': 'out'})
            assert r.json()['started']
            status = await wait_render(client, main)
            assert status['status'] == 'done', status
        output = exports / 'game' / 'out_001_Call.mp4'
        info = probe(output)
        kinds = {s['codec_type']: s for s in info['streams']}
        assert kinds['video']['codec_name'] == 'h264' and kinds['audio']['codec_name'] == 'aac'
        assert (kinds['video']['width'], kinds['video']['height']) == (1280, 720)
        assert abs(float(info['format']['duration']) - 5.5) < .15
        assert abs(float(kinds['audio']['duration']) - 5.5) < .15
        brightest, frames = mean_luma(output)
        assert frames > 100 and brightest <= 17, 'every frame is solid black (limited-range Y=16)'
        # Audio is real (not silence): the 440 Hz tone survives.
        vol = subprocess.run(['ffmpeg', '-v', 'info', '-i', str(output), '-af', 'volumedetect', '-vn', '-f', 'null', '-'],
                             capture_output=True, text=True).stderr
        assert float(vol.split('mean_volume:')[1].split('dB')[0]) > -40
    asyncio.run(run())


def test_audio_only_requires_audio_track_and_cancel_is_client_side(app_env):
    main, media, exports = app_env

    async def run():
        async with client_for(main) as client:
            r = await client.post('/api/clips', json={'path': 'silent.mp4', 'name': 'x', 'start_s': 1, 'end_s': 2, 'audio_only': True})
            assert r.status_code == 400
            assert r.json()['detail'] == 'This video has no audio track, so an audio-only clip cannot be created.'
            assert main.state['queues'].get('silent.mp4', []) == []
            r = await client.post('/api/clips', json={'path': 'silent.mp4', 'name': 'x', 'start_s': 1, 'end_s': 2})
            assert r.status_code == 200 and 'audio_only' not in r.json()['clips'][0]
    asyncio.run(run())


def test_mixed_reel_with_standard_and_audio_only_clips(app_env):
    main, media, exports = app_env

    async def run():
        async with client_for(main) as client:
            for body in ({'name': 'play', 'start_s': 1, 'end_s': 3}, {'name': 'talk', 'start_s': 10, 'end_s': 13, 'audio_only': True}):
                assert (await client.post('/api/clips', json={'path': 'game.mp4', **body})).status_code == 200
            r = await client.post('/api/render', json={'path': 'game.mp4', 'mode': 'both', 'prefix': 'mix'})
            assert r.json()['started']
            status = await wait_render(client, main)
            assert status['status'] == 'done', status
        reel = probe(exports / 'game' / 'mix_reel.mp4')
        assert abs(float(reel['format']['duration']) - 5) < .3
        video = next(s for s in reel['streams'] if s['codec_type'] == 'video')
        assert (video['width'], video['height']) == (320, 180)
        standard = probe(exports / 'game' / 'mix_001_play.mp4')
        assert next(s for s in standard['streams'] if s['codec_type'] == 'video')['width'] == 320
        audio_only = probe(exports / 'game' / 'mix_002_talk.mp4')
        assert next(s for s in audio_only['streams'] if s['codec_type'] == 'video')['width'] == 1280
    asyncio.run(run())


def test_selecting_another_video_never_interrupts_render_and_renders_queue(app_env, monkeypatch):
    main, media, exports = app_env
    original = main.run_ffmpeg

    async def slow_ffmpeg(args, *rest):
        # Real FFmpeg, read at 2x realtime, so the render is still active
        # while the user selects other videos.
        index = args.index('-i')
        return await original([*args[:index], '-readrate', '2', *args[index:]], *rest)
    monkeypatch.setattr(main, 'run_ffmpeg', slow_ffmpeg)

    async def run():
        mark = diag.sequence
        async with client_for(main) as client:
            await client.post('/api/clips', json={'path': 'game.mp4', 'name': 'long', 'start_s': 0, 'end_s': 8})
            await client.post('/api/clips', json={'path': 'other.mp4', 'name': 'second', 'start_s': 1, 'end_s': 3})
            assert (await client.post('/api/render', json={'path': 'game.mp4', 'mode': 'individual', 'prefix': 'a'})).json()['started']
            async with asyncio.timeout(20):
                while main.render_state.get('status') != 'rendering' or main.render_process is None:
                    await asyncio.sleep(.05)
            job_id, pid = main.render_state['job_id'], main.render_process.pid
            # Select other videos while rendering (what clicking in the list does).
            for path in ('other.mp4', 'silent.mp4', 'other.mp4'):
                r = await client.post('/api/source', json={'path': path})
                assert r.status_code == 200, r.text
                await asyncio.sleep(.3)
                assert main.render_state['job_id'] == job_id and main.render_state['status'] == 'rendering'
                assert main.render_process.pid == pid and main.render_process.returncode is None
            # Queue a second render while the first is active (no 409 any more).
            r = (await client.post('/api/render', json={'path': 'other.mp4', 'mode': 'individual', 'prefix': 'b'})).json()
            assert r == {'started': False, 'queued': True, 'position': 1}
            dup = await client.post('/api/render', json={'path': 'other.mp4', 'mode': 'individual', 'prefix': 'b'})
            assert dup.status_code == 409
            status = (await client.get('/api/render/status')).json()
            assert status['active'] and status['queued'][0]['path'] == 'other.mp4'
            # Editing a clip in the active render is blocked; queued ones are editable.
            game_clip = main.state['queues']['game.mp4'][0]
            r = await client.patch(f"/api/clips/{game_clip['id']}", json={'path': 'game.mp4', 'name': 'x', 'start_s': 0, 'end_s': 4})
            assert r.status_code == 409
            other_clip = main.state['queues']['other.mp4'][0]
            r = await client.patch(f"/api/clips/{other_clip['id']}", json={'path': 'other.mp4', 'name': 'edited', 'start_s': 2, 'end_s': 6})
            assert r.status_code == 200, r.text
            status = await wait_render(client, main, 180)
            assert status['status'] == 'done', status
        assert abs(float(probe(exports / 'game' / 'a_001_long.mp4')['format']['duration']) - 8) < .2
        # The queued render used the edited clip (name and 4 s duration).
        edited = exports / 'other' / 'b_001_edited.mp4'
        assert abs(float(probe(edited)['format']['duration']) - 4) < .2
        log = [diag.format(e) for e in diag.since(mark, 1000)]
        assert any('[Render]' in m and 'rendering continues; source selection changed' in m for m in log), log
        assert not any('rendering cancelled' in m for m in log)
    asyncio.run(run())


def test_clip_edit_validation_position_and_persistence(app_env):
    main, media, exports = app_env

    async def run():
        async with client_for(main) as client:
            for i in range(3):
                await client.post('/api/clips', json={'path': 'game.mp4', 'name': f'c{i}', 'start_s': i, 'end_s': i + 2})
            clips = main.state['queues']['game.mp4']
            target = clips[1]['id']
            url = f'/api/clips/{target}'
            bad = [
                ({'start_s': 5, 'end_s': 5}, 'Mark Out must be after Mark In'),
                ({'start_s': 5, 'end_s': 4}, 'Mark Out must be after Mark In'),
                ({'start_s': 1, 'end_s': 99}, 'after the end of the video'),
                ({'name': 'bad/name'}, 'cannot contain'),
                ({'name': '   '}, 'Enter a clip name'),
                ({'name': 'CON'}, 'reserved'),
            ]
            for change, message in bad:
                body = {'path': 'game.mp4', 'name': 'ok', 'start_s': 1, 'end_s': 3, **change}
                r = await client.patch(url, json=body)
                assert r.status_code == 400 and message in r.json()['detail'], (change, r.text)
            assert (await client.patch('/api/clips/missing', json={'path': 'game.mp4', 'name': 'a', 'start_s': 1, 'end_s': 2})).status_code == 404
            assert main.state['queues']['game.mp4'][1]['name'] == 'c1', 'failed edits change nothing'
            r = await client.patch(url, json={'path': 'game.mp4', 'name': 'Renamed', 'start_s': 7.25, 'end_s': 12.5, 'audio_only': True})
            assert r.status_code == 200, r.text
            names = [c['name'] for c in r.json()['clips']]
            assert names == ['c0', 'Renamed', 'c2'], 'queue position is preserved'
            edited = r.json()['clips'][1]
            assert edited['id'] == target and edited['start_s'] == 7.25 and edited['end_s'] == 12.5 and edited['audio_only']
            saved = json.loads(main.QUEUE_FILE.read_text())['queues']['game.mp4']
            assert saved[1] == edited, 'edit persisted to the queue file'
            r = await client.patch(url, json={'path': 'game.mp4', 'name': 'Renamed', 'start_s': 7.25, 'end_s': 12.5, 'audio_only': False})
            assert 'audio_only' not in r.json()['clips'][1]
            silent = (await client.post('/api/clips', json={'path': 'silent.mp4', 'name': 's', 'start_s': 1, 'end_s': 2})).json()['clips'][0]
            r = await client.patch(f"/api/clips/{silent['id']}", json={'path': 'silent.mp4', 'name': 's', 'start_s': 1, 'end_s': 2, 'audio_only': True})
            assert r.status_code == 400 and 'no audio track' in r.json()['detail']
    asyncio.run(run())
