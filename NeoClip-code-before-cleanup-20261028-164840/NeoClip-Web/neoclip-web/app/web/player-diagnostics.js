/* Observe native media events without changing playback or native controls. */
(() => {
    window.installNeoClipPlayerDiagnostics = (video, proxyId, sourcePath = () => '') => {
        const clientId = Date.now().toString(36) + '-' + Math.random().toString(36).slice(2);
        const pending = [];
        let sending = false;
        let lastMouseMove = 0;
        const number = value => Number.isFinite(Number(value)) ? Math.max(0, Number(value)) : 0;
        const marks = {waiting: 0, seeking: 0, load: 0, firstFrame: false};
        let lastDropped = 0;
        const bufferInfo = () => {
            // Read-only TimeRanges inspection; never touches playback state.
            try {
                const ranges = video.buffered;
                if (!ranges || !ranges.length) return {buffered_ahead: 0, buffered: ''};
                const now = Number(video.currentTime) || 0;
                let ahead = 0;
                const parts = [];
                for (let i = 0; i < ranges.length; i++) {
                    const start = ranges.start(i), end = ranges.end(i);
                    if (parts.length < 6) parts.push(`${start.toFixed(1)}-${end.toFixed(1)}`);
                    if (start <= now + 0.25 && end >= now) ahead = Math.max(ahead, end - now);
                }
                return {buffered_ahead: Math.max(0, ahead), buffered: parts.join(',').slice(0, 200)};
            } catch (_) { return {}; }
        };
        const frames = () => {
            try {
                const quality = video.getVideoPlaybackQuality?.();
                if (!quality) return {};
                return {dropped_frames: Math.max(0, quality.droppedVideoFrames | 0),
                    total_frames: Math.max(0, quality.totalVideoFrames | 0)};
            } catch (_) { return {}; }
        };
        const record = (event, detail = '', extra = {}) => {
            pending.push({
                ...bufferInfo(), ...frames(), ...extra,
                source: String(sourcePath() || '').slice(0, 512),
                event, at: Date.now(), media_time: number(video.currentTime),
                paused: video.paused, ready_state: video.readyState,
                network_state: video.networkState,
                hidden: document.visibilityState === 'hidden',
                proxy_id: String(proxyId() || '').slice(0, 64),
                detail: String(detail).slice(0, 160),
            });
            if (pending.length > 96) pending.shift();
        };
        const flush = async () => {
            if (sending || !pending.length) return;
            sending = true;
            const batch = pending.splice(0, 32);
            const controller = new AbortController();
            const timer = setTimeout(() => controller.abort(), 4000);
            try {
                await fetch('/api/player/diagnostics', {
                    method: 'POST', headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({client_id: clientId, events: batch}),
                    signal: controller.signal, keepalive: true,
                });
            } catch (_) {
                // Diagnostics must never interrupt playback or trigger recovery.
            } finally {
                clearTimeout(timer);
                sending = false;
            }
        };
        for (const event of ['loadstart', 'loadedmetadata', 'durationchange', 'emptied',
                'play', 'playing', 'pause', 'waiting', 'stalled', 'seeking', 'seeked',
                'ended', 'error', 'ratechange', 'volumechange', 'resize',
                'webkitpresentationmodechanged', 'webkitbeginfullscreen', 'webkitendfullscreen']) {
            video.addEventListener(event, () => {
                record(event,
                    `rate=${video.playbackRate}; tracks=${video.videoTracks?.length ?? '?'}; ` +
                    `size=${video.videoWidth}x${video.videoHeight}; error=${video.error?.code || 0}`);
                milestone(event);
            });
        }
        // Timed milestones: stall duration, seek latency and first frame after a
        // source change. These only observe events the browser already fires.
        const since = start => ({elapsed_ms: Math.max(0, Date.now() - start)});
        const milestone = event => {
            if (event === 'loadstart') { marks.load = Date.now(); marks.firstFrame = false; }
            else if (event === 'waiting') { if (!marks.waiting) marks.waiting = Date.now(); }
            else if (event === 'seeking') marks.seeking = Date.now();
            else if (event === 'seeked' && marks.seeking) {
                record('seek-complete', '', since(marks.seeking));
                marks.seeking = 0;
            }
            if ((event === 'playing' || (event === 'timeupdate' && !video.paused && video.readyState >= 3))
                    && marks.waiting) {
                record('stall-end', '', since(marks.waiting));
                marks.waiting = 0;
            }
            if (event === 'loadeddata' && !marks.firstFrame && marks.load) {
                marks.firstFrame = true;
                record('first-frame', '', since(marks.load));
            }
        };
        // timeupdate/loadeddata feed milestones only and are not logged themselves.
        for (const event of ['timeupdate', 'loadeddata']) video.addEventListener(event, () => milestone(event));
        window.neoclipPlayerMark = (event, detail = '') => record(String(event).slice(0, 48), detail);
        for (const kind of ['videoTracks', 'audioTracks']) {
            const tracks = video[kind];
            for (const event of ['addtrack', 'removetrack', 'change']) {
                tracks?.addEventListener?.(event, () => record(`${kind}:${event}`, `count=${tracks.length}`));
            }
        }
        video.addEventListener('pointerdown', event => record('pointerdown', event.pointerType), {passive: true});
        video.addEventListener('pointermove', event => {
            if (event.pointerType === 'mouse' && Date.now() - lastMouseMove >= 1000) {
                lastMouseMove = Date.now();
                record('pointermove', 'mouse');
            }
        }, {passive: true});
        if (typeof ResizeObserver === 'function') {
            let previous = '';
            new ResizeObserver(entries => {
                const box = entries[0]?.contentRect;
                if (!box) return;
                const size = `${Math.round(box.width)}x${Math.round(box.height)}`;
                if (size !== previous) { previous = size; record('layout-resize', size); }
            }).observe(video);
        }
        if (typeof MutationObserver === 'function') {
            new MutationObserver(records => {
                for (const recordItem of records) record(`attribute:${recordItem.attributeName}`);
            }).observe(video, {attributes: true, attributeFilter: ['src', 'controls']});
        }
        document.addEventListener('visibilitychange', () => {
            record('visibilitychange');
            void flush();
        });
        window.addEventListener('pagehide', () => { record('pagehide'); void flush(); });
        setInterval(flush, 5000);
        setInterval(() => {
            // Dropped frames are checked only while playing and logged on increase.
            if (video.paused || document.visibilityState === 'hidden') return;
            const dropped = frames().dropped_frames;
            if (Number.isFinite(dropped) && dropped > lastDropped + 5) record('dropped-frames', `+${dropped - lastDropped}`);
            if (Number.isFinite(dropped)) lastDropped = dropped;
        }, 10000);
        record('diagnostics-start');
    };
})();
