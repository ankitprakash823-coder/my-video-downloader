"use strict";

const navigationEntry = performance.getEntriesByType("navigation")[0];
if (navigationEntry?.type === "reload") {
  window.addEventListener("pageshow", () => {
    const root = document.documentElement;
    root.style.scrollBehavior = "auto";
    window.scrollTo(0, 0);
    requestAnimationFrame(() => root.style.removeProperty("scroll-behavior"));
  }, { once: true });
}

const form = document.querySelector("#url-form");
const input = document.querySelector("#video-url");
const pasteButton = document.querySelector("#paste-button");
const inspectButton = document.querySelector("#inspect-button");
const platformIcon = document.querySelector("#platform-icon");
const resultRegion = document.querySelector("#result-region");
const recentSection = document.querySelector("#recent-section");
const recentList = document.querySelector("#recent-list");
const toastRegion = document.querySelector("#toast-region");
const historyKey = "stillframe.recent.v1";

const platformIcons = {
  youtube: '<svg viewBox="0 0 20 20" fill="none" aria-hidden="true"><rect x="2.5" y="4.25" width="15" height="11.5" rx="3.1" stroke="currentColor" stroke-width="1.4"/><path d="m8.3 7 4.7 3-4.7 3V7Z" fill="currentColor"/></svg>',
  instagram: '<svg viewBox="0 0 20 20" fill="none" aria-hidden="true"><rect x="3" y="3" width="14" height="14" rx="4" stroke="currentColor" stroke-width="1.5"/><circle cx="10" cy="10" r="3.1" stroke="currentColor" stroke-width="1.5"/><circle cx="14.35" cy="5.8" r=".9" fill="currentColor"/></svg>',
  pinterest: '<svg viewBox="0 0 20 20" fill="none" aria-hidden="true"><path d="M10 2.8a7.2 7.2 0 0 0-2.62 13.91c-.03-.59-.01-1.3.14-1.94l1-4.25s-.25-.49-.25-1.21c0-1.14.66-1.99 1.48-1.99.7 0 1.04.52 1.04 1.14 0 .7-.45 1.75-.69 2.72-.2.82.41 1.49 1.22 1.49 1.46 0 2.59-1.54 2.59-3.77 0-1.97-1.42-3.35-3.45-3.35-2.35 0-3.73 1.76-3.73 3.58 0 .71.27 1.47.61 1.88.07.09.08.17.06.27l-.23.93c-.04.15-.12.18-.28.11-1.02-.47-1.66-1.95-1.66-3.14 0-2.56 1.86-4.91 5.37-4.91 2.82 0 5.01 2.01 5.01 4.69 0 2.8-1.77 5.06-4.22 5.06-.82 0-1.6-.43-1.87-.94l-.51 1.93c-.18.67-.67 1.51-.99 2.02.75.23 1.54.35 2.38.35a7.2 7.2 0 0 0 0-14.4Z" fill="currentColor"/></svg>',
  snapchat: '<svg viewBox="0 0 20 20" fill="none" aria-hidden="true"><path d="M10 3.2c-2.05 0-3.2 1.53-3.2 3.72 0 .55.08 1.3-.08 1.77-.17.51-.73.7-1.23.85-.24.07-.38.24-.35.46.04.28.41.37.72.5.44.18.92.42 1.05.82.16.47-.43.95-.85 1.12-.43.17-.9.22-.9.59 0 .3.42.42.8.47.55.08 1.2.07 1.72.46.37.28.36.75.81.89.43.14.9-.18 1.51-.18s1.08.32 1.51.18c.45-.14.44-.61.81-.89.51-.39 1.17-.38 1.72-.46.38-.05.8-.17.8-.47 0-.37-.47-.42-.9-.59-.42-.17-1.01-.65-.85-1.12.13-.4.61-.64 1.05-.82.31-.13.68-.22.72-.5.03-.22-.11-.39-.35-.46-.5-.15-1.06-.34-1.23-.85-.16-.47-.08-1.22-.08-1.77 0-2.19-1.15-3.72-3.2-3.72Z" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/></svg>',
  generic: '<svg viewBox="0 0 20 20" fill="none" aria-hidden="true"><circle cx="10" cy="10" r="7" stroke="currentColor" stroke-width="1.35"/><path d="m8.3 6.8 4.4 3.2-4.4 3.2V6.8Z" fill="currentColor"/></svg>',
};

let videoInfo = null;
let selectedQuality = null;
let selectedVideoQuality = null;
let selectedFormat = "mp4";
let downloadRunning = false;
let activeJobId = null;

function platformFromUrl(value) {
  try {
    const host = new URL(value).hostname.toLowerCase();
    if (host.includes("youtube.") || host === "youtu.be") return "youtube";
    if (host.includes("instagram.")) return "instagram";
    if (host.includes("pinterest.")) return "pinterest";
    if (host.includes("snapchat.")) return "snapchat";
  } catch {
    return "";
  }
  return value.trim() ? "generic" : "";
}

function setPlatformIcon(value) {
  const platform = platformFromUrl(value);
  platformIcon.innerHTML = platform ? platformIcons[platform] : "";
  platformIcon.classList.toggle("visible", Boolean(platform));
  platformIcon.setAttribute("aria-label", platform ? `${platform} detected` : "");
}

function formatDuration(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "Duration unavailable";
  const total = Math.floor(seconds);
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const remainder = total % 60;
  return hours
    ? `${hours}:${String(minutes).padStart(2, "0")}:${String(remainder).padStart(2, "0")}`
    : `${minutes}:${String(remainder).padStart(2, "0")}`;
}

function showToast(message, kind = "error") {
  const toast = document.createElement("div");
  toast.className = "toast";
  toast.setAttribute("role", kind === "error" ? "alert" : "status");
  const mark = document.createElement("span");
  mark.className = "toast-mark";
  mark.innerHTML = kind === "success"
    ? '<svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="m3.5 8 3 3 6-6" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>'
    : '<svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M8 4.2v4.4m0 2.8h.01" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>';
  const text = document.createElement("span");
  text.textContent = message;
  toast.append(mark, text);
  toastRegion.append(toast);
  window.setTimeout(() => {
    toast.classList.add("is-leaving");
    window.setTimeout(() => toast.remove(), 300);
  }, 4200);
}

async function responseJson(response) {
  try {
    return await response.json();
  } catch {
    const message = response.ok
      ? "The server returned an invalid response. Please try again."
      : "The server couldn’t complete the request. Please try again.";
    throw new Error(message);
  }
}

async function postJson(path, data) {
  const response = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(data),
  });
  const result = await responseJson(response);
  if (!response.ok) throw new Error(result.error || "Something went wrong. Please try again.");
  return result;
}

async function waitForVideoInfo(id) {
  while (true) {
    const response = await fetch(`/api/info/${encodeURIComponent(id)}`);
    const result = await responseJson(response);
    if (!response.ok) throw new Error(result.error || "The video lookup could not be completed.");
    if (result.status === "completed") return result.info;
    if (result.status === "error") throw new Error(result.error || "The video lookup could not be completed.");
    await new Promise((resolve) => window.setTimeout(resolve, 750));
  }
}

function showSkeleton() {
  resultRegion.replaceChildren(document.querySelector("#skeleton-template").content.cloneNode(true));
  resultRegion.setAttribute("aria-busy", "true");
}

function showEmptyResult() {
  resultRegion.replaceChildren();
  resultRegion.setAttribute("aria-busy", "false");
}

function updateInspectButton() {
  inspectButton.querySelector("span").textContent = videoInfo
    ? `Download ${selectedFormat.toUpperCase()}`
    : "Find video";
}

async function inspectVideo() {
  const url = input.value.trim();
  if (!url) {
    input.focus();
    showToast("Paste a video link to get started.");
    return;
  }
  if (downloadRunning) return;

  showSkeleton();
  inspectButton.disabled = true;
  try {
    const lookup = await postJson("/api/info", { url });
    videoInfo = await waitForVideoInfo(lookup.id);
    const options = videoInfo.options || [];
    selectedVideoQuality = options.find((option) => option.id !== "mp3" && option.available)?.id || null;
    const audioAvailable = options.some((option) => option.id === "mp3" && option.available);
    selectedFormat = selectedVideoQuality ? "mp4" : audioAvailable ? "mp3" : "mp4";
    selectedQuality = selectedFormat === "mp3" ? "mp3" : selectedVideoQuality;
    renderVideo(videoInfo);
    updateInspectButton();
  } catch (error) {
    videoInfo = null;
    selectedQuality = null;
    selectedVideoQuality = null;
    selectedFormat = "mp4";
    showEmptyResult();
    updateInspectButton();
    showToast(error.message);
  } finally {
    inspectButton.disabled = false;
  }
}

function renderVideo(info) {
  const card = document.createElement("article");
  card.className = "result-card";

  const top = document.createElement("div");
  top.className = "result-top";
  const thumbnail = document.createElement("div");
  thumbnail.className = "thumbnail-wrap";
  if (info.thumbnail) {
    const image = document.createElement("img");
    image.src = info.thumbnail;
    image.alt = `Thumbnail for ${info.title}`;
    image.loading = "lazy";
    image.referrerPolicy = "no-referrer";
    image.addEventListener("error", () => image.remove(), { once: true });
    thumbnail.append(image);
  }
  const duration = document.createElement("span");
  duration.className = "duration-badge";
  duration.textContent = formatDuration(info.duration);
  thumbnail.append(duration);

  const details = document.createElement("div");
  details.className = "video-details";
  const platform = document.createElement("span");
  platform.className = "detail-platform";
  const icon = document.createElement("span");
  icon.innerHTML = platformIcons[platformFromUrl(input.value) || "generic"];
  platform.append(icon, document.createTextNode(info.platform || "Video"));
  const title = document.createElement("h2");
  title.className = "video-title";
  title.textContent = info.title || "Untitled video";
  const uploader = document.createElement("p");
  uploader.className = "video-uploader";
  uploader.textContent = info.uploader || "Unknown creator";
  details.append(platform, title, uploader);
  top.append(thumbnail, details);

  const heading = document.createElement("div");
  heading.className = "option-heading";
  const headingTitle = document.createElement("h2");
  headingTitle.textContent = "Choose video quality";
  const headingHint = document.createElement("span");
  headingHint.textContent = "MP4 · ready to keep";
  heading.append(headingTitle, headingHint);

  const formatOptions = document.createElement("div");
  formatOptions.className = "format-options";
  formatOptions.setAttribute("role", "group");
  formatOptions.setAttribute("aria-label", "Download format");
  const mp4Available = (info.options || []).some((option) => option.id !== "mp3" && option.available);
  const mp3Available = (info.options || []).some((option) => option.id === "mp3" && option.available);
  for (const [format, titleText, description] of [
    ["mp4", "MP4 video", "Select quality"],
    ["mp3", "MP3 audio", "192 kbps"],
  ]) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "format-option";
    button.dataset.format = format;
    button.disabled = format === "mp4" ? !mp4Available : !mp3Available;
    button.dataset.available = String(format === "mp4" ? mp4Available : mp3Available);
    button.setAttribute("aria-pressed", "false");
    const copy = document.createElement("span");
    copy.className = "format-copy";
    const label = document.createElement("span");
    label.className = "format-label";
    label.textContent = titleText;
    const meta = document.createElement("span");
    meta.className = "format-meta";
    meta.textContent = description;
    const check = document.createElement("span");
    check.className = "format-check";
    check.setAttribute("aria-hidden", "true");
    check.innerHTML = '<svg viewBox="0 0 16 16" fill="none"><path d="m3.5 8 3 3 6-6" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';
    copy.append(label, meta);
    button.append(copy, check);
    button.addEventListener("click", () => selectFormat(format));
    formatOptions.append(button);
  }

  const qualityGrid = document.createElement("div");
  qualityGrid.className = "quality-grid";
  qualityGrid.setAttribute("role", "group");
  qualityGrid.setAttribute("aria-label", "MP4 video quality");
  for (const option of (info.options || []).filter((item) => item.id !== "mp3")) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "quality-option";
    button.dataset.quality = option.id;
    button.dataset.available = String(option.available);
    button.disabled = !option.available;
    button.setAttribute("aria-pressed", "false");
    const label = document.createElement("span");
    label.className = "quality-label";
    label.textContent = option.label;
    const meta = document.createElement("span");
    meta.className = "quality-meta";
    meta.textContent = `${option.size} · ${option.format}`;
    const check = document.createElement("svg");
    check.className = "quality-check";
    check.setAttribute("viewBox", "0 0 16 16");
    check.setAttribute("fill", "none");
    check.setAttribute("aria-hidden", "true");
    check.innerHTML = '<path d="m3.5 8 3 3 6-6" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>';
    button.append(label, meta, check);
    button.addEventListener("click", () => selectQuality(option.id, qualityGrid));
    qualityGrid.append(button);
  }

  const downloadRow = document.createElement("div");
  downloadRow.className = "download-row";
  const downloadActions = document.createElement("div");
  downloadActions.className = "download-actions";
  const downloadButton = document.createElement("button");
  downloadButton.className = "download-button";
  downloadButton.type = "button";
  downloadButton.innerHTML = '<svg viewBox="0 0 20 20" fill="none" aria-hidden="true"><path d="M10 3.5v8m0 0 3-3m-3 3-3-3M4.5 13.5v2A1.5 1.5 0 0 0 6 17h8a1.5 1.5 0 0 0 1.5-1.5v-2" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg><span>Download MP4</span>';
  downloadButton.disabled = !selectedQuality;
  downloadButton.addEventListener("click", () => startDownload(false));
  const fastDownloadButton = document.createElement("button");
  fastDownloadButton.className = "fast-download-button";
  fastDownloadButton.type = "button";
  fastDownloadButton.innerHTML = '<svg viewBox="0 0 20 20" fill="none" aria-hidden="true"><path d="M11.5 2.8 5.2 10h4l-.7 7.2 6.3-7.9h-4l.7-6.5Z" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg><span>Fast download <small>· up to 480p</small></span>';
  fastDownloadButton.disabled = !selectedQuality;
  fastDownloadButton.addEventListener("click", () => startDownload(true));
  downloadActions.append(downloadButton, fastDownloadButton);

  const progress = document.createElement("div");
  progress.className = "download-progress";
  progress.hidden = true;
  progress.setAttribute("aria-live", "polite");
  progress.innerHTML = '<div class="progress-caption"><span class="progress-label">Preparing your video…</span><span class="progress-number">0%</span></div><div class="progress-actions"><div class="progress-track" role="progressbar" aria-label="Download progress" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0"><div class="progress-fill"></div></div><button class="cancel-download-button" type="button" hidden>Cancel download</button></div>';
  const cancelButton = progress.querySelector(".cancel-download-button");
  cancelButton.addEventListener("click", cancelDownload);
  downloadRow.append(downloadActions, progress);

  const hint = document.createElement("p");
  hint.className = "download-hint";
  hint.textContent = "Your file is prepared on this device and delivered straight to your browser.";
  const audioNote = document.createElement("p");
  audioNote.className = "audio-format-note";
  audioNote.textContent = "Audio only · MP3 · 192 kbps";
  audioNote.hidden = true;
  card.append(top, formatOptions, heading, qualityGrid, audioNote, downloadRow, hint);
  resultRegion.replaceChildren(card);
  resultRegion.setAttribute("aria-busy", "false");
  bindMagneticEffect(downloadButton);
  selectQuality(selectedVideoQuality, qualityGrid);
  selectFormat(selectedFormat);
  card.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

function selectFormat(format) {
  selectedFormat = format;
  selectedQuality = format === "mp3" ? "mp3" : selectedVideoQuality;
  const videoGrid = resultRegion.querySelector(".quality-grid");
  const audioNote = resultRegion.querySelector(".audio-format-note");
  const headingTitle = resultRegion.querySelector(".option-heading h2");
  const headingHint = resultRegion.querySelector(".option-heading span");
  const downloadButton = resultRegion.querySelector(".download-button");
  const fastDownloadButton = resultRegion.querySelector(".fast-download-button");

  for (const button of resultRegion.querySelectorAll(".format-option")) {
    const selected = button.dataset.format === format;
    button.classList.toggle("selected", selected);
    button.setAttribute("aria-pressed", String(selected));
  }
  if (videoGrid) videoGrid.hidden = format === "mp3";
  if (audioNote) audioNote.hidden = format !== "mp3";
  if (headingTitle) headingTitle.textContent = format === "mp3" ? "Audio download" : "Choose video quality";
  if (headingHint) headingHint.textContent = format === "mp3" ? "MP3 · 192 kbps" : "MP4 · ready to keep";
  if (downloadButton) {
    downloadButton.querySelector("span").textContent = `Download ${format.toUpperCase()}`;
    if (!downloadRunning) downloadButton.disabled = !selectedQuality;
  }
  if (fastDownloadButton) {
    fastDownloadButton.hidden = format === "mp3";
    if (!downloadRunning) fastDownloadButton.disabled = !selectedQuality;
  }
  updateInspectButton();
}

function selectQuality(quality, grid = resultRegion.querySelector(".quality-grid")) {
  selectedQuality = quality;
  selectedVideoQuality = quality;
  if (!grid) return;
  for (const button of grid.querySelectorAll(".quality-option")) {
    const selected = button.dataset.quality === quality;
    button.classList.toggle("selected", selected);
    button.setAttribute("aria-pressed", String(selected));
  }
  const downloadButton = resultRegion.querySelector(".download-button");
  const fastDownloadButton = resultRegion.querySelector(".fast-download-button");
  if (!downloadRunning) {
    if (downloadButton) downloadButton.disabled = !quality;
    if (fastDownloadButton) fastDownloadButton.disabled = !quality;
  }
}

function setFormatControlsDisabled(disabled) {
  for (const button of resultRegion.querySelectorAll(".format-option, .quality-option")) {
    button.disabled = disabled || button.dataset.available !== "true";
  }
}

function updateDownloadProgress(progress, percent, label) {
  const fill = progress.querySelector(".progress-fill");
  const track = progress.querySelector(".progress-track");
  const number = progress.querySelector(".progress-number");
  const caption = progress.querySelector(".progress-label");
  caption.textContent = label;
  if (Number.isFinite(percent)) {
    fill.style.width = `${Math.max(0, Math.min(100, percent))}%`;
    number.textContent = `${Math.round(percent)}%`;
    track.setAttribute("aria-valuenow", String(Math.round(percent)));
  } else {
    fill.style.width = "28%";
    fill.style.animation = "shimmer 1.2s linear infinite";
    number.textContent = "…";
    track.removeAttribute("aria-valuenow");
  }
}

async function startDownload(fast = false) {
  if (!videoInfo || !selectedQuality || downloadRunning || (fast && selectedFormat === "mp3")) return;
  const format = selectedFormat;
  const quality = selectedQuality;
  const mediaLabel = format === "mp3" ? "audio" : "video";
  const historyLabel = fast ? "Fast · 480p" : format === "mp3" ? "MP3" : `MP4 · ${quality}`;
  const downloadButton = resultRegion.querySelector(".download-button");
  const fastDownloadButton = resultRegion.querySelector(".fast-download-button");
  const progress = resultRegion.querySelector(".download-progress");
  const cancelButton = progress?.querySelector(".cancel-download-button");
  if (!downloadButton || !fastDownloadButton || !progress || !cancelButton) return;

  downloadRunning = true;
  setFormatControlsDisabled(true);
  downloadButton.disabled = true;
  fastDownloadButton.disabled = true;
  const mayUseDirectStream = format === "mp4"
    && (fast || quality === "480p" || quality === "720p");
  progress.hidden = mayUseDirectStream;
  if (!mayUseDirectStream) {
    updateDownloadProgress(
      progress,
      0,
      fast ? "Starting fast download…" : `Starting ${format.toUpperCase()} download…`,
    );
  }
  try {
    const result = await postJson("/api/download", {
      url: input.value.trim(),
      quality,
      fast,
    });
    if (result.mode === "direct") {
      downloadRunning = false;
      activeJobId = null;
      setFormatControlsDisabled(false);
      downloadButton.disabled = false;
      fastDownloadButton.disabled = false;
      cancelButton.hidden = true;
      progress.hidden = true;
      saveToHistory(videoInfo.title, videoInfo.platform, historyLabel);
      showToast("Direct download is starting. Check your browser downloads.");
      window.location.assign(result.url);
      return;
    }

    const { id } = result;
    progress.hidden = false;
    updateDownloadProgress(
      progress,
      0,
      fast ? "Starting fast download…" : `Starting ${format.toUpperCase()} download…`,
    );
    activeJobId = id;
    cancelButton.hidden = false;
    await watchDownload(id, progress, downloadButton, fastDownloadButton, cancelButton, fast, format, mediaLabel, historyLabel);
  } catch (error) {
    downloadRunning = false;
    activeJobId = null;
    setFormatControlsDisabled(false);
    downloadButton.disabled = false;
    fastDownloadButton.disabled = false;
    cancelButton.hidden = true;
    progress.hidden = true;
    showToast(error.message);
  }
}

async function cancelDownload() {
  if (!activeJobId || !downloadRunning) return;
  const cancelButton = resultRegion.querySelector(".cancel-download-button");
  if (!cancelButton) return;
  cancelButton.disabled = true;
  cancelButton.textContent = "Stopping…";
  try {
    await postJson(`/api/download/${encodeURIComponent(activeJobId)}/cancel`, {});
  } catch (error) {
    cancelButton.disabled = false;
    cancelButton.textContent = "Cancel download";
    showToast(error.message);
  }
}

async function watchDownload(id, progress, button, fastButton, cancelButton, fast, format, mediaLabel, historyLabel) {
  while (downloadRunning) {
    await new Promise((resolve) => window.setTimeout(resolve, 350));
    const response = await fetch(`/api/download/${encodeURIComponent(id)}`);
    const job = await responseJson(response);
    if (!response.ok) throw new Error(job.error || "The download status is no longer available.");

    if (job.status === "downloading") {
      const percent = Number.isFinite(job.progress) ? job.progress : null;
      const amount = job.total_bytes ? ` · ${formatBytes(job.downloaded_bytes)} of ${formatBytes(job.total_bytes)}` : "";
      updateDownloadProgress(progress, percent, `Saving your ${mediaLabel}${amount}`);
    } else if (job.status === "processing") {
      updateDownloadProgress(progress, null, `Finishing your ${mediaLabel}…`);
    } else if (job.status === "queued") {
      updateDownloadProgress(progress, null, `Preparing your ${mediaLabel}…`);
    } else if (job.status === "cancelling") {
      updateDownloadProgress(progress, null, "Stopping your download…");
      cancelButton.disabled = true;
      cancelButton.textContent = "Stopping…";
    } else if (job.status === "cancelled") {
      downloadRunning = false;
      activeJobId = null;
      setFormatControlsDisabled(false);
      button.disabled = false;
      fastButton.disabled = false;
      progress.hidden = true;
      cancelButton.hidden = true;
      cancelButton.disabled = false;
      cancelButton.textContent = "Cancel download";
      showToast(`${format.toUpperCase()} download cancelled. Temporary files were removed.`, "success");
      return;
    } else if (job.status === "error") {
      throw new Error(job.error || "The download could not be completed.");
    } else if (job.status === "completed") {
      downloadRunning = false;
      activeJobId = null;
      updateDownloadProgress(progress, 100, `Your ${mediaLabel} is ready`);
      cancelButton.hidden = true;
      setFormatControlsDisabled(true);
      button.disabled = true;
      fastButton.disabled = true;

      const saveLink = document.createElement("a");
      saveLink.className = "download-button ready-download-link";
      saveLink.href = `/api/download/${encodeURIComponent(id)}/file`;
      saveLink.download = job.filename || (format === "mp3" ? "audio.mp3" : "video.mp4");
      saveLink.innerHTML = '<svg viewBox="0 0 20 20" fill="none" aria-hidden="true"><path d="M10 3.5v8m0 0 3-3m-3 3-3-3M4.5 13.5v2A1.5 1.5 0 0 0 6 17h8a1.5 1.5 0 0 0 1.5-1.5v-2" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg><span>Save to phone</span>';
      button.replaceWith(saveLink);
      updateDownloadProgress(progress, 100, "Ready — tap Save to phone to start saving");
      showToast("Your file is ready. Tap “Save to phone” to begin the download.", "success");

      saveLink.addEventListener("click", () => {
        saveToHistory(videoInfo.title, videoInfo.platform, historyLabel);
        window.setTimeout(() => {
          if (!saveLink.isConnected) return;
          saveLink.replaceWith(button);
          button.disabled = false;
          button.querySelector("span").textContent = `Download ${format.toUpperCase()} again`;
          fastButton.disabled = false;
          progress.hidden = true;
          setFormatControlsDisabled(false);
          showToast("Download started. Check your browser downloads or Android notifications.", "success");
        }, 1000);
      }, { once: true });
      return;
    }
  }
}

function formatBytes(bytes) {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB"];
  const index = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
  const value = bytes / (1024 ** index);
  return `${value.toFixed(index === 0 ? 0 : 1)} ${units[index]}`;
}

function getHistory() {
  try {
    const history = JSON.parse(localStorage.getItem(historyKey) || "[]");
    return Array.isArray(history) ? history : [];
  } catch {
    return [];
  }
}

function saveToHistory(title, platform, quality) {
  const history = getHistory();
  history.unshift({
    title,
    platform,
    source: platformFromUrl(input.value),
    quality,
    savedAt: new Date().toISOString(),
  });
  try {
    localStorage.setItem(historyKey, JSON.stringify(history.slice(0, 5)));
  } catch {
    showToast("The video is saved, but browser history storage is unavailable.", "success");
  }
  renderHistory();
}

function renderHistory() {
  const history = getHistory();
  recentSection.hidden = history.length === 0;
  recentList.replaceChildren();
  for (const item of history) {
    const row = document.createElement("li");
    row.className = "recent-item";
    const icon = document.createElement("span");
    icon.className = "recent-icon";
    icon.innerHTML = platformIcons[item.source] || platformIcons.generic;
    const copy = document.createElement("div");
    copy.className = "recent-copy";
    const name = document.createElement("p");
    name.className = "recent-name";
    name.textContent = item.title || "Saved video";
    const meta = document.createElement("p");
    meta.className = "recent-meta";
    meta.textContent = `${item.platform || "Video"} · ${String(item.quality || "").toUpperCase()}`;
    copy.append(name, meta);
    const date = document.createElement("time");
    date.className = "recent-date";
    date.dateTime = item.savedAt || "";
    date.textContent = item.savedAt ? new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric" }).format(new Date(item.savedAt)) : "";
    row.append(icon, copy, date);
    recentList.append(row);
  }
}

async function pasteFromClipboard() {
  try {
    const text = await navigator.clipboard.readText();
    if (!text.trim()) {
      input.focus();
      showToast("Your clipboard doesn’t contain a link.");
      return;
    }
    input.value = text.trim();
    setPlatformIcon(input.value);
    await inspectVideo();
  } catch {
    input.focus();
    showToast("Clipboard access isn’t available. Paste the link into the field instead.");
  }
}

function bindMagneticEffect(button) {
  if (!window.matchMedia("(hover: hover) and (pointer: fine)").matches) return;
  button.addEventListener("pointermove", (event) => {
    const bounds = button.getBoundingClientRect();
    button.style.setProperty("--mag-x", String((event.clientX - bounds.left) / bounds.width - 0.5));
    button.style.setProperty("--mag-y", String((event.clientY - bounds.top) / bounds.height - 0.5));
  });
  button.addEventListener("pointerleave", () => {
    button.style.setProperty("--mag-x", "0");
    button.style.setProperty("--mag-y", "0");
  });
}

input.addEventListener("input", () => setPlatformIcon(input.value));
input.addEventListener("paste", () => {
  window.setTimeout(() => {
    setPlatformIcon(input.value);
    if (input.value.trim()) inspectVideo();
  }, 0);
});

form.addEventListener("submit", (event) => {
  event.preventDefault();
  if (videoInfo && selectedQuality) startDownload();
  else inspectVideo();
});

pasteButton.addEventListener("click", pasteFromClipboard);

document.addEventListener("keydown", (event) => {
  const isPasteShortcut = (event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "v";
  if (isPasteShortcut && document.activeElement !== input && navigator.clipboard?.readText) {
    event.preventDefault();
    pasteFromClipboard();
  } else if (event.key === "Enter" && !event.isComposing && document.activeElement !== pasteButton) {
    if (videoInfo && selectedQuality && !downloadRunning) {
      event.preventDefault();
      startDownload();
    }
  }
});

document.querySelector("#clear-history").addEventListener("click", () => {
  try {
    localStorage.removeItem(historyKey);
  } catch {
    showToast("Browser history storage couldn’t be cleared.");
    return;
  }
  renderHistory();
});

if (window.matchMedia("(hover: hover) and (pointer: fine)").matches) {
  const pointerLight = document.querySelector(".pointer-light");
  let pointerX = 0;
  let pointerY = 0;
  let pointerFrame = 0;

  document.addEventListener("pointermove", (event) => {
    pointerX = event.clientX;
    pointerY = event.clientY;
    if (pointerFrame) return;

    pointerFrame = window.requestAnimationFrame(() => {
      pointerLight.style.transform = `translate3d(${pointerX}px, ${pointerY}px, 0)`;
      if (!document.body.classList.contains("pointer-active")) {
        document.body.classList.add("pointer-active");
      }
      pointerFrame = 0;
    });
  }, { passive: true });
}

setPlatformIcon(input.value);
renderHistory();
