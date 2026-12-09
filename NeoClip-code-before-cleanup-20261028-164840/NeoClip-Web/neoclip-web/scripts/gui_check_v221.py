"""Real-browser GUI acceptance check for V2.2.1 (Chromium via Playwright).

Usage:  python scripts/gui_check_v221.py http://127.0.0.1:8011 [screenshot_dir]
The server must have a video with audio named game.mp4 at the media root.
It adds, edits and removes clips in that video's queue, so do not point it at
production. It never renders.
"""
import sys
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8011"
SHOTS = Path(sys.argv[2] if len(sys.argv) > 2 else "gui-shots")
SHOTS.mkdir(parents=True, exist_ok=True)
results = []


def check(name, condition):
    results.append((name, bool(condition)))
    print(("PASS " if condition else "FAIL ") + name)


with sync_playwright() as p:
    browser = p.chromium.launch()
    page = browser.new_page(viewport={"width": 420, "height": 900})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(BASE)
    page.request.delete(BASE + "/api/clips?path=game.mp4")
    check("version label shows V2.2.1", page.locator(".version").inner_text() == "V2.2.1")
    check("custom PiP button removed", page.locator("#pipButton").count() == 0)
    check("custom speed panel removed", page.locator("#playbackSpeed, .speed-control").count() == 0)
    check("native controls kept", page.locator("video").get_attribute("controls") is not None)
    page.get_by_text("game.mp4", exact=False).first.click()
    page.wait_for_function("typeof currentlyUsingProxy !== 'undefined' && currentlyUsingProxy", timeout=60000)
    buttons = page.locator(".mark-controls button").all_inner_texts()
    check("Audio Only is immediately right of Add Clip", buttons == ["Mark In", "Mark Out", "Add Clip", "Audio Only"])
    page.evaluate("markInSeconds = 2; markOutSeconds = 6.5; updateMarkStatus()")
    page.fill("#clipName", "Voice")
    page.screenshot(path=str(SHOTS / "1-editor.png"), full_page=True)

    page.click("#audioOnlyButton")
    dialog = page.locator("#audioOnlyDialog")
    expect(dialog).to_be_visible()
    check("confirmation text", "Are you sure you want audio only?" in dialog.inner_text())
    page.screenshot(path=str(SHOTS / "2-audio-confirm.png"))
    page.click("#audioOnlyCancel")
    expect(dialog).to_be_hidden()
    state = page.request.get(BASE + "/api/state?path=game.mp4").json()
    check("Cancel adds nothing", state["clips"] == [])
    check("Cancel keeps marks and name", page.input_value("#clipName") == "Voice")

    page.click("#audioOnlyButton")
    page.click("#audioOnlyConfirm")
    page.wait_for_selector(".clip .badge.audio")
    state = page.request.get(BASE + "/api/state?path=game.mp4").json()
    clip = state["clips"][0]
    check("Confirm queues an audio-only clip with name and marks",
          clip["audio_only"] and clip["name"] == "Voice" and clip["start_s"] == 2 and clip["end_s"] == 6.5)
    check("queue row labelled Audio only", "Audio only" in page.locator(".clip").first.inner_text())

    page.locator(".clip-open").first.click()
    edit = page.locator("#clipEditDialog")
    expect(edit).to_be_visible()
    check("editor shows source read-only",
          page.input_value("#editClipSource") == "game.mp4" and page.locator("#editClipSource").get_attribute("readonly") is not None)
    check("editor shows times", page.input_value("#editClipIn") == "00:00:02.000" and page.input_value("#editClipOut") == "00:00:06.500")
    check("editor shows duration", "4.500 s" in page.inner_text("#editClipDuration"))
    page.screenshot(path=str(SHOTS / "3-edit-dialog.png"))
    page.fill("#editClipOut", "1")
    check("invalid times are rejected in the dialog",
          "after Mark In" in page.inner_text("#editClipError") and page.locator("#editClipSave").is_disabled())
    page.click("#editClipCancel")
    expect(edit).to_be_hidden()
    check("Cancel leaves clip unchanged",
          page.request.get(BASE + "/api/state?path=game.mp4").json()["clips"][0] == clip)

    page.locator(".clip-open").first.click()
    page.fill("#editClipName", "Voice edited")
    page.fill("#editClipIn", "3")
    page.fill("#editClipOut", "0:09.25")
    page.check('input[name="editClipMode"][value="standard"]')
    check("live duration updates", "6.250 s" in page.inner_text("#editClipDuration"))
    page.click("#editClipSave")
    expect(edit).to_be_hidden()
    page.wait_for_function("document.querySelector('.clip strong')?.textContent.includes('Voice edited')")
    after = page.request.get(BASE + "/api/state?path=game.mp4").json()["clips"][0]
    check("Save Changes persists all fields",
          after["id"] == clip["id"] and after["name"] == "Voice edited" and after["start_s"] == 3
          and after["end_s"] == 9.25 and "audio_only" not in after)
    check("badge removed after switching to standard", page.locator(".clip .badge.audio").count() == 0)
    page.screenshot(path=str(SHOTS / "4-after-edit.png"), full_page=True)

    page.set_viewport_size({"width": 1280, "height": 900})
    page.screenshot(path=str(SHOTS / "5-desktop.png"), full_page=True)
    check("no page errors", not errors)
    if errors:
        print("\n".join(errors))
    page.request.delete(BASE + "/api/clips?path=game.mp4")
    browser.close()

failed = [n for n, ok in results if not ok]
print(f"{len(results) - len(failed)}/{len(results)} GUI checks passed")
sys.exit(1 if failed else 0)
