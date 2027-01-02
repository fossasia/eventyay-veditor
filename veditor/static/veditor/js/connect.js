(function () {
    "use strict";

    var form = document.querySelector(".veditor-room-recording-form");
    if (!form) return;

    var scheduleEl = document.getElementById("veditor-schedule-data");
    var scheduleTalks = [];
    try {
        scheduleTalks = scheduleEl ? JSON.parse(scheduleEl.textContent || "[]") : [];
    } catch (_e) {
        scheduleTalks = [];
    }

    var roomSelect = form.querySelector("[name='room']");
    var dateInput = form.querySelector("[name='target_date']");
    var anchorSelect = form.querySelector("[name='anchor_talk']");
    var startInput = form.querySelector("[name='recording_start']");
    var urlInput = form.querySelector("[name='video_url']");
    var fileInput = form.querySelector("[name='video_file']");
    var replaceIdInput = form.querySelector("[name='replace_recording_id']");
    var probedDurInput = form.querySelector("[name='probed_duration_seconds']");
    var probedCreationTimeInput = form.querySelector("[name='probed_creation_time']");
    var csrfInput = form.querySelector("[name='csrfmiddlewaretoken']");

    var previewBox = document.getElementById("veditor-probe-preview");
    var replaceBanner = document.getElementById("veditor-replace-banner");
    var replaceCancelBtn = document.getElementById("btn-cancel-replace");
    var urlPanel = document.getElementById("veditor-source-url-panel");
    var filePanel = document.getElementById("veditor-source-file-panel");
    var modeButtons = form.querySelectorAll(".js-source-mode");
    var probeUrlBtn = document.getElementById("btn-probe-video-url");

    var currentDuration = null;
    var probeGeneration = 0;
    var preReplaceStart = null;
    var startWasSetByReplace = false;
    var activeMode = fileInput && fileInput.files && fileInput.files.length ? "file" : "url";

    function setSourceMode(mode) {
        activeMode = mode === "file" ? "file" : "url";
        modeButtons.forEach(function (btn) {
            var isSelected = btn.getAttribute("data-mode") === activeMode;
            btn.setAttribute("aria-pressed", isSelected ? "true" : "false");
            btn.classList.toggle("btn-primary", isSelected);
            btn.classList.toggle("btn-default", !isSelected);
        });
        if (urlPanel) urlPanel.hidden = activeMode !== "url";
        if (filePanel) filePanel.hidden = activeMode !== "file";
        if (activeMode === "url" && fileInput) fileInput.value = "";
        if (activeMode === "file" && urlInput) urlInput.value = "";
        clearPreview();
    }

    function formatDuration(seconds) {
        if (!seconds || seconds <= 0) return "";
        var totalMins = Math.round(seconds / 60);
        var hrs = Math.floor(totalMins / 60);
        var mins = totalMins % 60;
        if (hrs && mins) return hrs + "h " + mins + "m";
        if (hrs) return hrs + "h";
        return Math.max(1, mins) + "m";
    }

    function parseFilenameStart(name) {
        if (!name) return null;
        var zoom = name.match(/GMT(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})/);
        if (zoom) {
            return zoom[1] + "-" + zoom[2] + "-" + zoom[3] + "T" + zoom[4] + ":" + zoom[5] + ":" + zoom[6] + "Z";
        }
        return null;
    }

    function filterAnchorOptions(preferredId) {
        if (!anchorSelect) return;
        var room = roomSelect ? roomSelect.value : "";
        var targetDate = dateInput ? dateInput.value : "";
        var prevVal = preferredId || anchorSelect.value;

        var matching = scheduleTalks.filter(function (t) {
            if (room && t.room !== room) return false;
            if (targetDate && t.date !== targetDate) return false;
            return true;
        });

        anchorSelect.innerHTML = "";
        var autoOpt = document.createElement("option");
        autoOpt.value = "";
        autoOpt.textContent = "Auto-detect from metadata / filename / schedule";
        anchorSelect.appendChild(autoOpt);

        matching.forEach(function (t) {
            var opt = document.createElement("option");
            opt.value = t.id;
            opt.textContent = t.start_hm + " - " + t.title;
            if (t.id === prevVal) opt.selected = true;
            anchorSelect.appendChild(opt);
        });
    }

    function clearPreview() {
        probeGeneration += 1;
        currentDuration = null;
        if (probedDurInput) probedDurInput.value = "";
        if (probedCreationTimeInput) probedCreationTimeInput.value = "";
        if (previewBox) {
            previewBox.hidden = true;
            previewBox.innerHTML = "";
        }
    }

    function renderPreview(data) {
        if (!previewBox) return;
        previewBox.innerHTML = "";

        if (data.error) {
            previewBox.hidden = false;
            var errEl = document.createElement("div");
            errEl.className = "text-danger small";
            errEl.textContent = data.error;
            previewBox.appendChild(errEl);
            return;
        }

        if (!data.duration_seconds && data.probe_supported === false) {
            previewBox.hidden = false;
            var infoEl = document.createElement("div");
            infoEl.className = "text-muted small";
            infoEl.textContent = "Pre-flight URL probe is not enabled on this VEditor server; duration and matches will be detected on attach.";
            previewBox.appendChild(infoEl);
            return;
        }

        if (!data.duration_seconds) return;

        currentDuration = data.duration_seconds;
        if (probedDurInput) probedDurInput.value = String(data.duration_seconds);
        if (probedCreationTimeInput) probedCreationTimeInput.value = data.detected_creation_time || "";
        previewBox.hidden = false;

        var durLine = document.createElement("p");
        durLine.className = "veditor-preview-line";
        durLine.innerHTML = "<strong>Detected Duration:</strong> ";
        durLine.appendChild(document.createTextNode(data.duration_label || formatDuration(data.duration_seconds)));
        previewBox.appendChild(durLine);

        var covered = data.covered_talks || [];
        var covLine = document.createElement("p");
        covLine.className = "veditor-preview-line";
        covLine.innerHTML = "<strong>Covered Sessions:</strong> ";
        if (covered.length) {
            covLine.appendChild(
                document.createTextNode(
                    covered.map(function (t) { return t.title + " (" + t.start_hm + ")"; }).join(", ")
                )
            );
        } else {
            covLine.appendChild(document.createTextNode("No full sessions matched — select the first session above to anchor start time."));
        }
        previewBox.appendChild(covLine);

        (data.partial_talks || []).forEach(function (t) {
            var warn = document.createElement("div");
            warn.className = "alert alert-warning veditor-preview-warning";
            warn.textContent = "Partial Session Warning: " + t.title + " (" + t.start_hm + ") — only ~" + t.captured_minutes + " mins captured in this file.";
            previewBox.appendChild(warn);
        });
    }

    function requestProbePreview(extra) {
        if (!csrfInput) return;
        var gen = ++probeGeneration;
        var body = new FormData();
        body.append("csrfmiddlewaretoken", csrfInput.value);
        body.append("action", "probe_room_recording");
        if (roomSelect) body.append("room", roomSelect.value);
        if (dateInput && dateInput.value) body.append("target_date", dateInput.value);
        if (anchorSelect && anchorSelect.value) body.append("anchor_talk", anchorSelect.value);
        if (startInput && startInput.value) body.append("recording_start", startInput.value);
        if (extra && extra.video_url) body.append("video_url", extra.video_url);
        if (extra && extra.duration_seconds) body.append("duration_seconds", String(extra.duration_seconds));
        if (extra && extra.filename) body.append("filename", extra.filename);
        if (extra && extra.creation_time) body.append("creation_time", extra.creation_time);

        fetch(form.getAttribute("action") || window.location.href, {
            method: "POST",
            body: body,
            credentials: "same-origin",
        })
            .then(function (resp) { return resp.json(); })
            .then(function (data) {
                if (gen !== probeGeneration) return;
                renderPreview(data);
            })
            .catch(function () {});
    }

    function probeLocalFile(file) {
        if (!file) {
            clearPreview();
            return;
        }
        var gen = ++probeGeneration;
        var video = document.createElement("video");
        video.preload = "metadata";
        var objectUrl = URL.createObjectURL(file);
        video.onloadedmetadata = function () {
            var dur = video.duration;
            URL.revokeObjectURL(objectUrl);
            if (gen !== probeGeneration) return;
            if (!isFinite(dur) || dur <= 0) {
                clearPreview();
                return;
            }
            var fnStart = parseFilenameStart(file.name);
            requestProbePreview({
                duration_seconds: dur,
                filename: file.name,
                creation_time: fnStart || "",
            });
        };
        video.onerror = function () {
            URL.revokeObjectURL(objectUrl);
            if (gen !== probeGeneration) return;
            clearPreview();
        };
        video.src = objectUrl;
    }

    function probeCurrentSource() {
        if (activeMode === "file" && fileInput && fileInput.files && fileInput.files[0]) {
            if (currentDuration) {
                requestProbePreview({
                    duration_seconds: currentDuration,
                    filename: fileInput.files[0].name,
                });
            } else {
                probeLocalFile(fileInput.files[0]);
            }
        } else if (activeMode === "url" && urlInput && urlInput.value.trim()) {
            requestProbePreview({ video_url: urlInput.value.trim() });
        }
    }

    modeButtons.forEach(function (btn) {
        btn.addEventListener("click", function () {
            setSourceMode(btn.getAttribute("data-mode"));
        });
    });

    if (roomSelect) {
        roomSelect.addEventListener("change", function () {
            filterAnchorOptions("");
            probeCurrentSource();
        });
    }
    if (dateInput) {
        dateInput.addEventListener("change", function () {
            filterAnchorOptions("");
            probeCurrentSource();
        });
    }
    if (anchorSelect) {
        anchorSelect.addEventListener("change", probeCurrentSource);
    }
    if (fileInput) {
        fileInput.addEventListener("change", function () {
            clearPreview();
            probeLocalFile(fileInput.files[0]);
        });
    }
    if (urlInput) {
        urlInput.addEventListener("input", function () {
            clearPreview();
        });
        urlInput.addEventListener("blur", function () {
            if (urlInput.value.trim()) requestProbePreview({ video_url: urlInput.value.trim() });
        });
    }
    if (probeUrlBtn) {
        probeUrlBtn.addEventListener("click", function () {
            if (urlInput && urlInput.value.trim()) requestProbePreview({ video_url: urlInput.value.trim() });
        });
    }

    function exitReplacementMode() {
        if (replaceIdInput) replaceIdInput.value = "";
        if (replaceBanner) replaceBanner.hidden = true;
        if (startWasSetByReplace && startInput) {
            startInput.value = preReplaceStart || "";
        }
        startWasSetByReplace = false;
        preReplaceStart = null;
    }

    document.querySelectorAll(".js-add-segment").forEach(function (btn) {
        btn.addEventListener("click", function () {
            exitReplacementMode();
            if (roomSelect) roomSelect.value = btn.getAttribute("data-room") || "";
            if (dateInput) dateInput.value = btn.getAttribute("data-date") || "";
            filterAnchorOptions(btn.getAttribute("data-anchor-id") || "");
            form.scrollIntoView({ behavior: "smooth", block: "nearest" });
        });
    });

    document.querySelectorAll(".js-replace-segment").forEach(function (btn) {
        btn.addEventListener("click", function () {
            if (!startWasSetByReplace) {
                preReplaceStart = startInput ? startInput.value : "";
            }
            if (roomSelect) roomSelect.value = btn.getAttribute("data-room") || "";
            if (dateInput) dateInput.value = btn.getAttribute("data-date") || "";
            if (replaceIdInput) replaceIdInput.value = btn.getAttribute("data-recording-id") || "";
            if (startInput) {
                startInput.value = btn.getAttribute("data-start") || "";
                startWasSetByReplace = true;
            }
            if (replaceBanner) replaceBanner.hidden = false;
            filterAnchorOptions("");
            form.scrollIntoView({ behavior: "smooth", block: "nearest" });
        });
    });

    if (replaceCancelBtn) {
        replaceCancelBtn.addEventListener("click", exitReplacementMode);
    }

    setSourceMode(activeMode);
    filterAnchorOptions("");
})();
