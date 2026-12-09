/* Neoclip.exe: Editor/Settings tabs. Does nothing on the self-hosted server.
 *
 * The Settings tab talks to the Windows app through window.pywebview.api
 * (desktop/api.py). Settings are applied when NeoClip restarts.
 */
(function () {
    "use strict";

    const params = new URLSearchParams(location.search);
    let info = null;
    let data = null;          // last api.load() result
    let saved = null;         // settings as stored on disk
    let validateTimer = null;

    const $ = (id) => document.getElementById(id);
    const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
    }[c]));
    const bytes = (n) => n >= 1e9 ? (n / 1e9).toFixed(1) + " GB" :
        n >= 1e6 ? (n / 1e6).toFixed(0) + " MB" : Math.round(n / 1e3) + " KB";

    function api() {
        return window.pywebview && window.pywebview.api ? window.pywebview.api : null;
    }

    function waitForApi(timeoutMs = 8000) {
        if (api() && api().load) return Promise.resolve(api());
        return new Promise((resolve) => {
            const done = () => resolve(api());
            window.addEventListener("pywebviewready", done, {once: true});
            setTimeout(done, timeoutMs);
        });
    }

    async function loadInfo() {
        try {
            const reply = await fetch("/api/desktop/info", {cache: "no-store"});
            if (!reply.ok) return null;
            return await reply.json();
        } catch (_) {
            return null;
        }
    }

    // ------------------------------------------------------------ layout
    function buildTabs() {
        const main = document.querySelector("main");
        const version = main.querySelector(".version");
        if (version) version.textContent = `V${info.build} · Windows (${info.build_label})`;
        document.title = "NeoClip";

        const tabs = document.createElement("div");
        tabs.className = "desktop-tabs";
        tabs.setAttribute("role", "tablist");
        tabs.innerHTML =
            '<button type="button" role="tab" id="tabEditor" aria-controls="editorView" aria-selected="true">Editor</button>' +
            '<button type="button" role="tab" id="tabSettings" aria-controls="settingsView" aria-selected="false">Settings</button>';
        (version || main.firstChild).after(tabs);

        // Move the existing editor sections into one view without touching
        // their ids or listeners; the editor keeps managing them itself.
        const editor = document.createElement("div");
        editor.id = "editorView";
        editor.setAttribute("role", "tabpanel");
        const sections = [...main.children].filter((el) => el.tagName === "SECTION");
        tabs.after(editor);
        sections.forEach((section) => editor.appendChild(section));

        const settings = document.createElement("section");
        settings.id = "settingsView";
        settings.className = "settings-view hidden";
        settings.setAttribute("role", "tabpanel");
        settings.setAttribute("aria-labelledby", "tabSettings");
        settings.innerHTML = '<div class="panel"><h2>Settings</h2><p class="status">Loading settings…</p></div>';
        editor.after(settings);

        $("tabEditor").addEventListener("click", () => showTab("editor"));
        $("tabSettings").addEventListener("click", () => showTab("settings"));
    }

    function showTab(name) {
        const settings = name === "settings";
        $("tabEditor").setAttribute("aria-selected", String(!settings));
        $("tabSettings").setAttribute("aria-selected", String(settings));
        $("editorView").classList.toggle("hidden", settings);
        $("settingsView").classList.toggle("hidden", !settings);
        if (settings) {
            const video = $("video");
            if (video && !video.paused) video.pause();
            if (!data) renderSettings();
        }
        window.scrollTo({top: 0});
    }

    function applyEditorFacts() {
        if (!info.allow_delete) {
            const button = document.querySelector('button[onclick="deleteVideo()"]');
            if (button && button.closest(".panel")) button.closest(".panel").classList.add("hidden");
        }
        const output = $("editClipOutput");
        if (output) output.value = `${info.output_folder}\\<video name>\\`;
    }

    // ---------------------------------------------------------- settings
    function field(key) {
        return document.querySelector(`[data-key="${key}"]`);
    }

    function collect() {
        const values = Object.assign({}, saved);
        document.querySelectorAll("#settingsView [data-key]").forEach((el) => {
            const key = el.dataset.key;
            if (el.type === "checkbox") values[key] = el.checked;
            else if (el.dataset.type === "int") values[key] = parseInt(el.value || "0", 10) || 0;
            else values[key] = el.value.trim();
        });
        if ($("ffmpegBundled") && $("ffmpegBundled").checked) values.ffmpeg_folder = "";
        return values;
    }

    function pathSetting(key, label, help) {
        return `<div class="setting">
            <label for="set_${key}">${label}</label>
            <div class="path-row">
                <input type="text" id="set_${key}" data-key="${key}" spellcheck="false" autocomplete="off">
                <button type="button" data-browse="${key}">Browse…</button>
                <button type="button" data-open="${key}">Open</button>
            </div>
            <p class="help">${help}</p>
            <p class="error-text" id="err_${key}" role="alert"></p>
        </div>`;
    }

    function selectSetting(key, label, options, help, type = "") {
        const opts = options.map(([value, text]) =>
            `<option value="${esc(value)}">${esc(text)}</option>`).join("");
        return `<div class="setting">
            <label for="set_${key}">${label}</label>
            <select id="set_${key}" data-key="${key}" ${type ? `data-type="${type}"` : ""}>${opts}</select>
            ${help ? `<p class="help">${help}</p>` : ""}
            <p class="error-text" id="err_${key}" role="alert"></p>
        </div>`;
    }

    function numberSetting(key, label, min, max, help) {
        return `<div class="setting">
            <label for="set_${key}">${label}</label>
            <input type="number" id="set_${key}" data-key="${key}" data-type="int" min="${min}" max="${max}" step="1">
            ${help ? `<p class="help">${help}</p>` : ""}
            <p class="error-text" id="err_${key}" role="alert"></p>
        </div>`;
    }

    function checkSetting(key, label, help) {
        return `<div class="check-row">
            <input type="checkbox" id="set_${key}" data-key="${key}">
            <div><label for="set_${key}">${label}</label>${help ? `<p class="help">${help}</p>` : ""}</div>
        </div>`;
    }

    function hardwareList(hw) {
        if (!hw || !hw.nvidia) return '<p class="help">Hardware has not been tested yet.</p>';
        return '<ul class="hw-list">' + ["nvidia", "intel", "amd"].map((vendor) => {
            const item = hw[vendor] || {};
            return `<li><span>${esc(item.label || vendor)}</span>` +
                (item.available ? '<span class="ok">Working</span>'
                                : `<span class="no">${esc(item.detail || "Not available")}</span>`) + "</li>";
        }).join("") + '<li><span>CPU (libx264)</span><span class="ok">Always available (fallback)</span></li></ul>';
    }

    function recommendedKbps() {
        const height = parseInt(field("proxy_height")?.value || "240", 10);
        return (data.choices.proxy_kbps[String(height)] || 1000);
    }

    function renderSettings() {
        const view = $("settingsView");
        const bridge = api();
        if (!bridge || !data) {
            view.innerHTML = `<div class="panel"><h2>Settings</h2>
                <p class="status">Settings can only be changed inside the NeoClip window.</p>
                <p class="mono">Video folder: ${esc(info.input_folder)}<br>Output folder: ${esc(info.output_folder)}</p></div>`;
            return;
        }
        const c = data.choices;
        const running = data.running || {};
        const hwOptions = Object.entries(c.hardware);
        const heightOptions = c.proxy_heights.map((h) => [h, {
            240: "240p — fastest, smallest (default)", 360: "360p — sharper", 480: "480p — good detail",
            720: "720p HD — slower to build", 1080: "1080p Full HD — slowest, largest"
        }[h] || `${h}p`]);
        view.innerHTML = `
            <div class="panel">
                <h2>Settings</h2>
                <p class="settings-intro">Changes are saved to your Windows profile and take effect when NeoClip restarts.</p>
                <p class="mono">Running now: ${esc(running.build_label || data.build_label)} · preview ${esc(running.proxy_height)}p
                    · encoders ${esc((running.pipelines || []).concat(["cpu"]).filter((v, i, a) => a.indexOf(v) === i).join(" → "))}</p>
            </div>
            <div id="settingsBanner"></div>

            <div class="panel">
                <h2>Folders</h2>
                ${pathSetting("input_folder", "Video folder (input)",
                    "NeoClip lists the videos in this folder and its subfolders. A mapped drive or \\\\NAS\\share path works.")}
                ${pathSetting("output_folder", "Output folder (finished clips)",
                    "Each source video gets its own subfolder here. Must not be inside the video folder.")}
                ${pathSetting("data_folder", "App data & preview cache",
                    "Clip queue, editor positions and preview files. Previews can use several GB; pick a drive with space.")}
            </div>

            <div class="panel">
                <h2>Preview (proxy) quality</h2>
                <p class="help">NeoClip plays a lightweight preview copy while you edit. Exported clips always use the original video at full quality.</p>
                <div class="settings-grid">
                    ${selectSetting("proxy_height", "Preview size", heightOptions, "", "int")}
                    ${numberSetting("proxy_video_kbps", "Preview video bit rate (kb/s)", 0, 20000,
                        '<span id="kbpsHelp"></span>')}
                    ${selectSetting("proxy_audio_kbps", "Preview audio bit rate",
                        c.proxy_audio.map((k) => [k, `${k} kb/s${k === 96 ? " (default)" : ""}`]), "", "int")}
                    ${numberSetting("proxy_retention_days", "Keep finished previews for (days)", 1, 365,
                        "Previews are deleted after this many days and rebuilt if needed.")}
                </div>
                <p class="help">Changing the preview quality builds new previews the next time you open each video. Previews made at the old quality stay on disk until you remove them below.</p>
                <div class="inline-actions">
                    <button type="button" id="cacheRefresh">Show preview cache usage</button>
                    <button type="button" id="cacheClear">Delete previews from other quality settings</button>
                </div>
                <div id="cacheInfo"></div>
                ${checkSetting("clear_previews_on_restart", "Delete all previews when NeoClip restarts",
                    "Frees disk space; every video's preview is rebuilt when opened.")}
            </div>

            <div class="panel">
                <h2>Hardware & performance</h2>
                ${selectSetting("hardware", "Video encoding hardware", hwOptions,
                    "Automatic uses the best working option below and falls back to the CPU if a video does not work with it.")}
                <div id="hwList">${hardwareList(data.hardware)}</div>
                <div class="inline-actions"><button type="button" id="hwDetect">Test hardware again</button></div>
                <div class="settings-grid">
                    ${numberSetting("cpu_threads", "CPU threads for FFmpeg", 1, c.cpu_count,
                        `This PC has ${c.cpu_count} logical processors. Higher is faster but leaves less for other apps.`)}
                    ${selectSetting("pause_mode", "When you switch videos, background previews…", [
                        ["suspend", "Pause and resume (fastest)"], ["restart", "Stop and restart later (most compatible)"]],
                        "Use “stop and restart” if switching videos ever freezes a preview.")}
                </div>
            </div>

            <div class="panel">
                <h2>Clips & rendering</h2>
                ${selectSetting("audio_only_size", "Audio-only clip picture size",
                    c.audio_only_sizes.map((s) => [s, s + (s === "1280x720" ? " (default)" : "")]),
                    "Audio-only clips are MP4 files with the original sound and a black picture.")}
                ${checkSetting("allow_delete", "Show “Delete this video” in the editor",
                    "Turn off to protect source videos from being deleted from inside NeoClip.")}
            </div>

            <div class="panel">
                <h2>FFmpeg</h2>
                <div class="check-row"><input type="radio" name="ffmpegChoice" id="ffmpegBundled">
                    <div><label for="ffmpegBundled">Use the FFmpeg included with NeoClip (recommended)</label></div></div>
                <div class="check-row"><input type="radio" name="ffmpegChoice" id="ffmpegCustom">
                    <div><label for="ffmpegCustom">Use my own FFmpeg folder</label></div></div>
                <div id="ffmpegCustomRow">${pathSetting("ffmpeg_folder", "FFmpeg folder",
                    "The folder that contains ffmpeg.exe and ffprobe.exe.")}</div>
                <p class="mono">In use: ${esc(data.paths.ffmpeg || "not found")}<br>${esc(data.paths.ffmpeg_version)}</p>
            </div>

            <div class="panel">
                <h2>App</h2>
                ${checkSetting("start_maximized", "Open NeoClip maximized")}
                <div class="inline-actions">
                    <button type="button" id="openLogs">Open log folder</button>
                    <button type="button" id="restoreDefaults">Restore default settings</button>
                </div>
                <p class="mono">Settings file: ${esc(data.paths.settings_file)}<br>Log: ${esc(data.paths.log_file)}</p>
            </div>

            <div class="settings-actions">
                <span id="saveState" class="save-state" aria-live="polite"></span>
                <button type="button" id="discardSettings">Undo changes</button>
                <button type="button" id="saveSettings" class="primary">Save &amp; restart NeoClip</button>
            </div>`;

        fill(saved);
        wire(bridge);
        showValidation(data.validation);
        if (data.first_run || params.get("welcome") === "1") {
            banner("Welcome to NeoClip. Choose the folder with your videos and where finished clips should go, then select Save & restart.", "");
        }
    }

    function fill(values) {
        document.querySelectorAll("#settingsView [data-key]").forEach((el) => {
            const value = values[el.dataset.key];
            if (el.type === "checkbox") el.checked = !!value;
            else el.value = value ?? "";
        });
        const custom = !!values.ffmpeg_folder;
        $("ffmpegBundled").checked = !custom;
        $("ffmpegCustom").checked = custom;
        $("ffmpegCustomRow").classList.toggle("hidden", !custom);
        updateKbpsHelp();
        markDirty();
    }

    function updateKbpsHelp() {
        const help = $("kbpsHelp");
        if (help) help.textContent = `0 = recommended for this size (${recommendedKbps()} kb/s).`;
    }

    function markDirty() {
        const dirty = JSON.stringify(collect()) !== JSON.stringify(saved);
        $("saveState").textContent = dirty ? "You have unsaved changes." : "No unsaved changes.";
        return dirty;
    }

    function banner(text, kind) {
        $("settingsBanner").innerHTML = text
            ? `<div class="settings-banner ${kind}" role="status">${esc(text)}</div>` : "";
    }

    function showValidation(result) {
        document.querySelectorAll("#settingsView .error-text").forEach((el) => { el.textContent = ""; });
        document.querySelectorAll("#settingsView [aria-invalid]").forEach((el) => el.removeAttribute("aria-invalid"));
        const errors = (result && result.errors) || {};
        Object.entries(errors).forEach(([key, message]) => {
            const slot = $(`err_${key}`);
            if (slot) slot.textContent = message;
            const input = field(key);
            if (input) input.setAttribute("aria-invalid", "true");
        });
        $("saveSettings").disabled = Object.keys(errors).length > 0;
        const warnings = (result && result.warnings) || [];
        if (Object.keys(errors).length) {
            banner("Fix the highlighted settings before saving.", "error");
        } else if (warnings.length) {
            banner(warnings.join(" "), "warn");
        } else if ($("settingsBanner").querySelector(".error, .warn")) {
            banner("", "");
        }
    }

    function scheduleValidate(bridge) {
        clearTimeout(validateTimer);
        markDirty();
        validateTimer = setTimeout(async () => showValidation(await bridge.validate(collect())), 250);
    }

    function wire(bridge) {
        const view = $("settingsView");
        view.addEventListener("input", (e) => {
            if (e.target.dataset.key === "proxy_height") updateKbpsHelp();
            scheduleValidate(bridge);
        });
        view.addEventListener("change", (e) => {
            if (e.target.name === "ffmpegChoice") {
                $("ffmpegCustomRow").classList.toggle("hidden", !$("ffmpegCustom").checked);
            }
            if (e.target.dataset.key === "proxy_height") updateKbpsHelp();
            scheduleValidate(bridge);
        });
        view.querySelectorAll("[data-browse]").forEach((button) => button.addEventListener("click", async () => {
            const input = field(button.dataset.browse);
            const picked = await bridge.choose_folder(input.value);
            if (picked) { input.value = picked; scheduleValidate(bridge); }
        }));
        view.querySelectorAll("[data-open]").forEach((button) => button.addEventListener("click", async () => {
            const result = await bridge.open_path(field(button.dataset.open).value);
            if (!result.ok) banner(result.error, "warn");
        }));
        $("hwDetect").addEventListener("click", async () => {
            $("hwList").innerHTML = '<p class="help">Testing NVIDIA, Intel and AMD encoders…</p>';
            const folder = $("ffmpegCustom").checked ? field("ffmpeg_folder").value : "";
            const result = await bridge.detect_hardware(folder);
            $("hwList").innerHTML = result.error ? `<p class="error-text">${esc(result.error)}</p>` : hardwareList(result);
        });
        $("cacheRefresh").addEventListener("click", () => showCache(bridge));
        $("cacheClear").addEventListener("click", async () => {
            if (!confirm("Delete preview files made with other quality settings? Your videos and clips are not affected.")) return;
            const result = await bridge.clear_unused_previews();
            banner(`Removed ${result.removed.length} old preview folder(s), freeing ${bytes(result.freed_bytes)}.`, "");
            showCache(bridge);
        });
        $("openLogs").addEventListener("click", () => bridge.open_logs());
        $("restoreDefaults").addEventListener("click", async () => {
            const defaults = await bridge.defaults();
            fill(Object.assign({}, defaults));
            scheduleValidate(bridge);
            banner("Defaults restored in the form. Select Save & restart to keep them.", "");
        });
        $("discardSettings").addEventListener("click", () => { fill(saved); scheduleValidate(bridge); banner("", ""); });
        $("saveSettings").addEventListener("click", () => save(bridge));
    }

    async function showCache(bridge) {
        const info = await bridge.preview_cache();
        $("cacheInfo").innerHTML = info.folders.length
            ? '<ul class="cache-list">' + info.folders.map((f) =>
                `<li>${esc(f.name)} — ${bytes(f.bytes)}${f.current ? " (in use)" : ""}</li>`).join("") + "</ul>"
            : '<p class="help">No preview files yet.</p>';
    }

    async function save(bridge) {
        try {
            const status = await (await fetch("/api/render/status", {cache: "no-store"})).json();
            if ((status.active || status.queued) &&
                    !confirm("Clips are rendering. Restarting NeoClip now stops the render. Continue?")) return;
        } catch (_) { /* engine busy; continue */ }
        $("saveSettings").disabled = true;
        $("saveState").textContent = "Saving…";
        const result = await bridge.save(collect(), true);
        showValidation(result);
        if (result.saved) {
            $("saveState").textContent = "Saved. NeoClip is restarting…";
            banner("Settings saved. NeoClip will reopen in a few seconds.", "");
        } else {
            $("saveState").textContent = "Not saved.";
        }
    }

    // --------------------------------------------------------------- init
    async function selfTest(bridge) {
        const checks = {};
        try {
            checks.tabs = !!$("tabSettings") && !!$("tabEditor");
            showTab("settings");
            checks.settings_form = !!field("input_folder") && !!field("proxy_height") && !!field("hardware");
            checks.input_folder = field("input_folder").value;
            const result = await bridge.validate(collect());
            checks.validation_ok = result.ok;
            checks.validation_errors = result.errors;
            field("proxy_height").value = "480";
            updateKbpsHelp();
            checks.kbps_help = $("kbpsHelp").textContent;
            checks.dirty_detected = markDirty();
            fill(saved);
            showTab("editor");
            checks.editor_visible = !$("editorView").classList.contains("hidden");
            checks.hls_loaded = typeof window.Hls === "function";
            checks.desktop_info = info;
            const ok = checks.tabs && checks.settings_form && checks.validation_ok &&
                checks.dirty_detected && checks.editor_visible && checks.hls_loaded &&
                checks.kbps_help.includes("2500");
            await bridge.report_selftest({ok, checks});
        } catch (error) {
            await bridge.report_selftest({ok: false, error: String(error), checks});
        }
    }

    async function init() {
        info = await loadInfo();
        if (info) {
            window.NEOCLIP_PROXY_HEIGHT = info.proxy_height;
            window.NEOCLIP_PROXY_RETENTION_DAYS = info.proxy_retention_days;
        }
        if (!info || !info.desktop) return;   // self-hosted server: unchanged UI
        document.documentElement.classList.add("neoclip-desktop");
        buildTabs();
        applyEditorFacts();
        const bridge = await waitForApi();
        if (bridge) {
            try {
                data = await bridge.load();
                saved = Object.assign({}, data.settings);
            } catch (error) {
                console.warn("Settings could not load", error);
            }
        }
        renderSettings();
        if (params.get("settings") === "1") showTab("settings");
        if (params.get("selftest") === "1" && bridge) selfTest(bridge);
    }

    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
    else init();
})();
