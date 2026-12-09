# NeoClip V2.2.1 changelog

Branch `release/v2.2.1`, based on V2.2 test code (`neoclip-playback` at
`45e6be2`, build `2.2.0-playback.4`, tag `v2.2.0-playback.4`). Not deployed to
production. Build string: `2.2.1`; GUI shows `V2.2.1`.

## Added
- Current-video proxy priority (NC-221-01): selecting Video B pauses Video A's
  proxy encode, builds B, then resumes A automatically. Default pause uses
  process suspension (same encoder run continues). `NEOCLIP_PROXY_PAUSE_MODE=restart`
  instead stops A and rebuilds it from 00:00 later.
- Managed proxy queue (NC-221-02): states queued / building / paused / retrying /
  complete, duplicate prevention, at most `NEOCLIP_MAX_SUSPENDED_PROXIES` (2)
  suspended encoders, `GET /api/proxy/queue`. Incomplete generations are never
  served as finished proxies.
- Render queue (NC-221-03): starting a render while one runs queues it (FIFO)
  instead of returning 409. Selecting other videos never cancels, pauses or
  restarts a render.
- Diagnostics (NC-221-04): one event log in the format
  `[Proxy] Video A — generation paused; reason=current video changed`, repeat
  coalescing, `GET /api/diagnostics/events`, `GET /api/diagnostics/resources`,
  a 30 s `[System]` sample only while work is running, browser stall / seek /
  first-frame / dropped-frame reporting. Audio interruptions are labelled
  "inferred" because browsers expose no audio-underrun event.
- Audio Only button (NC-221-05) right of Add Clip with a confirmation dialog;
  renders black 1280x720 H.264 + AAC MP4 from Mark In/Out; labelled in the
  queue; clear error when the source has no audio.
- Editable queued clips (NC-221-06): click a queued clip to edit name, In, Out
  and Standard/Audio-only; validation, position preserved, saved to the shared
  queue; clips in an active render are locked. `PATCH /api/clips/{id}`.

## Removed
- Custom Picture-in-Picture button and code (NC-221-07). Native PiP untouched.
- Custom playback-speed panel (NC-221-08). Native speed control kept; chosen
  speed is remembered across proxy transitions.

## Fixed
- Shared-queue merge discarded edits to an existing clip; edits now apply in place.

## Deployment
- `scripts/deploy_v221_test.py inspect|deploy --ref <sha>|rollback` — test server
  (port 8001) only; builds image `neoclip:v2.2.1`, tags the old test image
  `neoclip:v2.2-test-rollback`, verifies production container identity unchanged.
