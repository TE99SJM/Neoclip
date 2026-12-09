// V2.2.1 (NC-221-07/08): the custom speed panel and PiP button are gone; the
// browser's native speed menu and native PiP stay available and the chosen
// native speed survives proxy reattachment.
const {readFileSync} = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const html = readFileSync(`${__dirname}/../app/web/index.html`, 'utf8');
const code = html.slice(html.indexOf('    // V2.2.1: the custom speed panel'),
    html.indexOf('    // Browser-owned video controls'));
assert.ok(code.includes('function applyPlaybackSpeed()'));
for (const removed of ['playbackSpeed', 'speedStatus', 'speed-control', 'pipButton', 'pipHelp',
        'togglePictureInPicture', 'updatePictureInPictureButton', 'requestPictureInPicture']) {
    assert.ok(!html.includes(removed), `${removed} must be removed`);
}
const videoTag = html.match(/<video\b[^>]*>/s)[0];
assert.match(videoTag, /\bcontrols\b/, 'native controls stay enabled');
assert.doesNotMatch(videoTag, /disablepictureinpicture|controlslist/i, 'native PiP and speed are not disabled');
assert.doesNotMatch(html, /disablePictureInPicture|\.controls\s*=|removeAttribute\(["']controls/);

const mediaEvents = {};
let rate = 1, defaultRate = 1, rateWrites = 0, defaultWrites = 0;
const video = {
    controls: true, currentTime: 29, paused: false, readyState: 4, error: null,
    get playbackRate() { return rate; },
    set playbackRate(value) { rateWrites++; rate = value; },
    get defaultPlaybackRate() { return defaultRate; },
    set defaultPlaybackRate(value) { defaultWrites++; defaultRate = value; },
    play() { assert.fail('Speed handling must not restart playback'); },
    pause() { assert.fail('Speed handling must not pause playback'); },
    load() { assert.fail('Metadata refresh must not reload playback'); },
    addEventListener(name, fn) { mediaEvents[name] = fn; },
};
vm.runInNewContext(code, {video});
for (let i = 0; i < 600; i++) mediaEvents.loadedmetadata();
assert.equal(rateWrites, 0, 'repeated metadata sends no redundant rate commands (Safari)');
assert.equal(defaultWrites, 0);
// A choice made in the browser's own speed menu becomes the remembered speed.
rate = 2; mediaEvents.ratechange();
assert.equal(defaultRate, 2);
const writes = rateWrites;
for (let i = 0; i < 600; i++) mediaEvents.loadedmetadata();
assert.equal(rateWrites, writes, 'native choice survives metadata without a rate command');
// A proxy transition resets the element; the temporary reset is ignored and
// the native choice is restored once the new attachment loads.
video.readyState = 0; rate = 1; mediaEvents.ratechange();
video.readyState = 3; mediaEvents.loadedmetadata();
assert.equal(rate, 2, 'proxy transition does not reset the native speed');
assert.equal(video.paused, false);
console.log('Custom speed panel and PiP removed; native controls kept; native speed survives proxy transitions');
