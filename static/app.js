// PicScan Web-UI (100% lokal, keine externen Abhängigkeiten)

const $ = (id) => document.getElementById(id);

let currentConfig = null;
let lastWorkerState = "idle";
let reviewItems = [];
let selectedIndex = -1;
let activeFilter = "review";
let eventSource = null;
let searchItems = [];
let searchTotal = 0;
let searchLoading = false;
const SEARCH_PAGE_SIZE = 60;
let searchTotals = { images: 0, videos: 0 };
let activeSearchTag = "";
let inspectedItem = null;

function parseKeywords(raw) {
  if (Array.isArray(raw)) return raw;
  try {
    const parsed = JSON.parse(raw || "[]");
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

function showToast(message, isError = false) {
  const el = $("toast");
  el.textContent = message;
  el.style.borderColor = isError ? "#ef4444" : "#3b82f6";
  el.classList.remove("hidden");
  clearTimeout(showToast._timer);
  showToast._timer = setTimeout(() => el.classList.add("hidden"), 3500);
}

async function api(url, options = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.detail || `Fehler ${res.status}`);
  }
  return data;
}

function formatEta(seconds) {
  if (!seconds || seconds <= 0) return "Restzeit: –";
  const m = Math.floor(seconds / 60);
  const s = seconds % 60;
  if (m >= 60) {
    const h = Math.floor(m / 60);
    return `Restzeit: ca. ${h}h ${m % 60}m`;
  }
  return `Restzeit: ca. ${m}m ${s}s`;
}

function badgeClass(cat) {
  if (cat === "wichtig") return "badge-good";
  if (cat === "unwichtig") return "badge-muted";
  if (cat === "video") return "badge-info";
  if (cat === "review" || cat === "unklar") return "badge-warn";
  return "badge-err";
}

function catLabel(cat) {
  if (cat === "wichtig") return "Wichtig";
  if (cat === "unwichtig") return "Unwichtig";
  if (cat === "video") return "Video";
  if (cat === "review" || cat === "unklar") return "Review";
  return cat || "Offen";
}

// --- Tabs & Ansichtswechsel ---
function switchView(viewName) {
  document.querySelectorAll(".tab").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === viewName);
  });
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
  $(`tab-${viewName}`).classList.add("active");
  if (viewName === "review") {
    loadReviewList();
  } else if (viewName === "search") {
    loadSearchFacets();
    runSearch();
  } else if (viewName === "map") {
    initAndLoadMap();
  } else if (viewName === "people") {
    loadPeopleTab();
  }
}

document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => switchView(btn.dataset.tab));
});

$("card-stat-review").addEventListener("click", () => {
  const count = Number($("stat-review").textContent || "0");
  if (count <= 0) return;
  activeFilter = "review";
  selectedIndex = 0;
  document.querySelectorAll("#review-filters .chip").forEach((c) => {
    c.classList.toggle("active", c.dataset.filter === "review");
  });
  switchView("review");
});

$("btn-review-back").addEventListener("click", () => switchView("dashboard"));

function updateReviewCardState(reviewCount) {
  const count = Number(reviewCount || 0);
  $("stat-review").textContent = count;
  const card = $("card-stat-review");
  const hint = $("stat-review-hint");
  if (card) card.classList.toggle("clickable", count > 0);
  if (hint) hint.classList.toggle("hidden", count <= 0);
}

// --- Dashboard & SSE ---
function renderStatus(snap) {
  const stats = snap.stats || {};
  $("stat-total").textContent = stats.total ?? 0;
  $("stat-wichtig").textContent = stats.wichtig ?? 0;
  $("stat-unwichtig").textContent = stats.unwichtig ?? 0;
  updateReviewCardState(stats.review ?? 0);
  if ($("stat-videos")) $("stat-videos").textContent = stats.videos ?? 0;
  $("stat-copied").textContent = stats.copied ?? 0;
  $("stat-duplicates").textContent = stats.duplicates ?? 0;
  $("stat-errors").textContent = stats.errors ?? 0;

  const stateLabels = {
    idle: "Bereit",
    scanning: "Scanne Ordner…",
    scanning_faces: "Erkenne Gesichter…",
    analyzing: "Verarbeite Medien…",
    copying: "Kopiere Dateien…",
    paused: "Pausiert",
    completed: "Abgeschlossen",
    cancelled: "Abgebrochen",
    error: "Fehler aufgetreten",
  };
  $("worker-state-title").textContent = stateLabels[snap.state] || snap.state;
  $("worker-phase").textContent = snap.phase_message || "";

  let pct = 0;
  let progressLabel = "0 %";
  if (snap.state === "scanning") {
    const disc = snap.discovered_total || 0;
    const sc = snap.scanned_count || 0;
    pct = disc > 0 ? Math.min(100, Math.round((sc / disc) * 100)) : 0;
    progressLabel = disc > 0 ? `${pct} % (${sc}/${disc} eingelesen)` : "0 %";
  } else if (["analyzing", "copying", "paused", "scanning_faces"].includes(snap.state)) {
    const runTotal = snap.total_this_run || 0;
    const runDone = snap.processed_this_run || 0;
    pct = runTotal > 0 ? Math.min(100, Math.round((runDone / runTotal) * 100)) : 0;
    progressLabel = runTotal > 0 ? `${pct} % (${runDone}/${runTotal})` : "0 %";
  } else if (snap.state === "completed") {
    const runTotal = snap.total_this_run || 0;
    const runDone = snap.processed_this_run || 0;
    pct = 100;
    progressLabel = runTotal > 0 ? `100 % (${runDone}/${runTotal})` : "100 %";
  } else {
    const pendingCount = stats.pending || 0;
    pct = 0;
    progressLabel = pendingCount > 0 ? `0 % (0/${pendingCount} offen)` : "0 %";
  }
  $("progress-fill").style.width = `${pct}%`;
  $("progress-percent").textContent = progressLabel;
  $("progress-speed").textContent = `${snap.images_per_min || 0} Medien/Min.`;
  $("progress-eta").textContent = formatEta(snap.eta_seconds);

  const prevState = lastWorkerState;
  lastWorkerState = snap.state || "idle";
  const running = ["scanning", "analyzing", "copying", "scanning_faces"].includes(snap.state);
  const paused = snap.state === "paused";
  const hasPending = (stats.pending || 0) > 0;

  // Live-Fortschritt im Tab Personensuche aktualisieren
  const pProg = $("people-scan-progress");
  if (pProg) {
    const faceRunning = snap.state === "scanning_faces";
    pProg.classList.toggle("hidden", !faceRunning);
    $("btn-face-scan").disabled = running || paused;
    $("btn-face-cluster").disabled = running || paused;
    $("btn-face-cancel").classList.toggle("hidden", !faceRunning);
    if (faceRunning) {
      $("people-progress-fill").style.width = `${pct}%`;
      $("people-progress-text").textContent = progressLabel;
      $("people-progress-phase").textContent = snap.phase_message || "";
    }
    if (prevState === "scanning_faces" && snap.state === "completed") {
      loadPeopleTab(true);
    }
  }

  $("btn-start").classList.toggle("hidden", running || paused || (!running && !paused && hasPending));
  $("btn-rescan").disabled = running || paused;
  $("btn-dash-pick-source").disabled = running || paused;
  $("dash-source-dir").disabled = running || paused;
  $("btn-pause").disabled = !running;
  $("btn-pause").classList.toggle("hidden", paused);

  const showResume = paused || (!running && hasPending);
  $("btn-resume").classList.toggle("hidden", !showResume);
  $("btn-resume").textContent = paused
    ? "Fortsetzen"
    : `Fortsetzen (${stats.pending} offen)`;
  $("btn-cancel").classList.toggle("hidden", !(running || paused));

  const errEl = $("worker-error");
  if (snap.last_error) {
    errEl.textContent = snap.last_error;
    errEl.classList.remove("hidden");
  } else {
    errEl.classList.add("hidden");
  }

  if (snap.current_item) {
    $("live-empty").classList.add("hidden");
    $("live-preview").classList.remove("hidden");
    const item = snap.current_item;
    if (item.thumbnail_name) {
      $("live-img").src = `/api/thumbnails/${encodeURIComponent(item.thumbnail_name)}`;
    }
    $("live-filename").textContent = item.file_name || "–";
    $("live-relpath").textContent = item.rel_path || "";
    $("live-reason").textContent = item.ai_reason || "";
    const b = $("live-cat-badge");
    b.className = `badge ${badgeClass(item.ai_category)}`;
    b.textContent = catLabel(item.ai_category);
    $("live-confidence").textContent = item.ai_confidence
      ? `Konfidenz: ${Math.round(item.ai_confidence * 100)} %`
      : "";
  } else {
    $("live-empty").classList.remove("hidden");
    $("live-preview").classList.add("hidden");
  }
}

function connectSSE() {
  if (eventSource) eventSource.close();
  eventSource = new EventSource("/api/events");
  const handle = (ev) => {
    try {
      renderStatus(JSON.parse(ev.data));
    } catch {}
  };
  eventSource.addEventListener("status", handle);
  eventSource.addEventListener("progress", handle);
  eventSource.addEventListener("completed", (ev) => {
    handle(ev);
    showToast("Verarbeitung abgeschlossen.");
  });
  eventSource.addEventListener("error", (ev) => {
    if (ev.data) handle(ev);
  });
}

// Dashboard Buttons
$("btn-start").addEventListener("click", async () => {
  try {
    await api("/api/run/start", { method: "POST", body: JSON.stringify({ retry_errors: false }) });
    showToast("Scan gestartet.");
  } catch (err) {
    showToast(err.message, true);
  }
});

async function applySourceDirAndRescan(newPath) {
  const cleaned = (newPath || "").trim();
  if (!cleaned) {
    showToast("Bitte einen gültigen Eingangsordner angeben.", true);
    return;
  }
  $("dash-source-dir").value = cleaned;

  const payload = { ...(currentConfig || {}), source_dir: cleaned };
  const saved = await api("/api/config", {
    method: "PUT",
    body: JSON.stringify(payload),
  });
  currentConfig = saved.config;

  showToast("Eingangsordner gespeichert — lese Inhalt ein und indiziere…");
  const res = await api("/api/run/rescan", {
    method: "POST",
    body: JSON.stringify({ force_reanalyze: false }),
  });
  renderStatus(res.status);
  showToast(
    `Eingangsordner eingelesen: ${res.result.found} Medien (${res.result.new} neu, ${res.result.removed} entfernt).`
  );
}

$("btn-dash-pick-source").addEventListener("click", async () => {
  try {
    const data = await api("/api/pick-folder", {
      method: "POST",
      body: JSON.stringify({
        title: "Eingangsordner (Quelle) wählen",
        initial_dir: $("dash-source-dir").value.trim(),
      }),
    });
    if (data.path) {
      await applySourceDirAndRescan(data.path);
    }
  } catch (err) {
    showToast(err.message, true);
  }
});

$("dash-source-dir").addEventListener("keydown", async (e) => {
  if (e.key === "Enter") {
    e.preventDefault();
    try {
      await applySourceDirAndRescan($("dash-source-dir").value);
    } catch (err) {
      showToast(err.message, true);
    }
  }
});

$("btn-rescan").addEventListener("click", async () => {
  try {
    const dashVal = $("dash-source-dir").value.trim();
    if (dashVal && (!currentConfig || dashVal !== currentConfig.source_dir)) {
      await applySourceDirAndRescan(dashVal);
      return;
    }
    const res = await api("/api/run/rescan", {
      method: "POST",
      body: JSON.stringify({ force_reanalyze: false }),
    });
    renderStatus(res.status);
    showToast(
      `Eingangsordner eingelesen: ${res.result.found} Medien (${res.result.new} neu, ${res.result.removed} entfernt).`
    );
  } catch (err) {
    showToast(err.message, true);
  }
});

$("btn-catalog-output").addEventListener("click", async () => {
  try {
    await api("/api/run/catalog-output", { method: "POST" });
    showToast("Zielordner-Aktualisierung (Geodaten & fehlende KI-Katalogisierung) gestartet.");
  } catch (err) {
    showToast(err.message, true);
  }
});

$("btn-rescan-force").addEventListener("click", async () => {
  if (!confirm("Input-Ordner neu einlesen und alle Medien für eine vollständige Neuanalyse vormerken? Originale bleiben unberührt.")) {
    return;
  }
  try {
    const res = await api("/api/run/rescan", {
      method: "POST",
      body: JSON.stringify({ force_reanalyze: true }),
    });
    renderStatus(res.status);
    showToast(
      `${res.result.found} Medien eingelesen (${res.result.reset} zur Neuanalyse markiert). Starte jetzt „Scan starten“.`
    );
  } catch (err) {
    showToast(err.message, true);
  }
});

$("btn-pause").addEventListener("click", async () => {
  await api("/api/run/pause", { method: "POST" });
  showToast("Scan wird nach dem aktuellen Medium pausiert.");
});
$("btn-resume").addEventListener("click", async () => {
  try {
    if (lastWorkerState === "paused") {
      await api("/api/run/resume", { method: "POST" });
      showToast("Scan wird fortgesetzt.");
    } else {
      await api("/api/run/start", { method: "POST", body: JSON.stringify({ retry_errors: false }) });
      showToast("Scan wird mit den ausstehenden Medien fortgesetzt.");
    }
  } catch (err) {
    showToast(err.message, true);
  }
});
$("btn-cancel").addEventListener("click", async () => {
  await api("/api/run/cancel", { method: "POST" });
  showToast("Scan wird abgebrochen (Fortschritt bleibt gespeichert).");
});

$("btn-copy-pending").addEventListener("click", async () => {
  try {
    const res = await api("/api/run/copy-pending", { method: "POST" });
    showToast(`${res.result.copied} Kopien erstellt (${res.result.errors} Fehler).`);
  } catch (err) {
    showToast(err.message, true);
  }
});

$("btn-retry-review").addEventListener("click", async () => {
  try {
    await api("/api/run/start", {
      method: "POST",
      body: JSON.stringify({ retry_errors: false, retry_review: true }),
    });
    showToast("Review-Bilder werden erneut analysiert.");
  } catch (err) {
    showToast(err.message, true);
  }
});

$("btn-retry-errors").addEventListener("click", async () => {
  try {
    await api("/api/run/start", { method: "POST", body: JSON.stringify({ retry_errors: true }) });
    showToast("Fehlerhafte Medien werden erneut geprüft.");
  } catch (err) {
    showToast(err.message, true);
  }
});

$("btn-reset-db").addEventListener("click", async () => {
  if (!confirm("Nur den lokalen PicScan-Index zurücksetzen? Originaldateien und erstellte Kopien bleiben unberührt.")) {
    return;
  }
  try {
    const res = await api("/api/run/reset", { method: "POST" });
    renderStatus(res.status);
    showToast("Index zurückgesetzt.");
  } catch (err) {
    showToast(err.message, true);
  }
});

// --- Review ---
async function loadReviewList() {
  const search = $("review-search").value.trim();
  const data = await api(
    `/api/images?filter_mode=${encodeURIComponent(activeFilter)}&search=${encodeURIComponent(search)}&limit=200`
  );
  reviewItems = data.items || [];
  renderReviewList();
  if (reviewItems.length > 0) {
    selectReviewIndex(Math.min(Math.max(selectedIndex, 0), reviewItems.length - 1));
  } else {
    selectedIndex = -1;
    $("detail-empty").classList.remove("hidden");
    $("detail-content").classList.add("hidden");
  }
}

function renderReviewList() {
  const container = $("review-list");
  if (!reviewItems.length) {
    container.innerHTML = '<div class="empty-state">Keine Bilder in dieser Ansicht.</div>';
    return;
  }
  container.innerHTML = "";
  reviewItems.forEach((item, idx) => {
    const div = document.createElement("div");
    div.className = `review-item ${idx === selectedIndex ? "selected" : ""}`;
    div.addEventListener("click", () => selectReviewIndex(idx));

    const img = document.createElement("img");
    img.loading = "lazy";
    if (item.thumbnail_name) {
      img.src = `/api/thumbnails/${encodeURIComponent(item.thumbnail_name)}`;
    }
    img.alt = item.file_name;

    const info = document.createElement("div");
    info.className = "review-item-info";

    const name = document.createElement("div");
    name.className = "review-item-name";
    name.textContent = item.file_name;
    name.title = item.file_name;

    const sub = document.createElement("div");
    sub.className = "review-item-sub";
    const badge = document.createElement("span");
    badge.className = `badge ${badgeClass(item.final_category || item.ai_category)}`;
    badge.textContent = catLabel(item.final_category || item.ai_category);
    const conf = document.createElement("span");
    conf.textContent = item.ai_confidence ? `${Math.round(item.ai_confidence * 100)} %` : item.status;
    sub.append(badge, conf);

    info.append(name, sub);
    div.append(img, info);
    container.appendChild(div);
  });
}

function selectReviewIndex(idx) {
  if (idx < 0 || idx >= reviewItems.length) return;
  selectedIndex = idx;
  const item = reviewItems[idx];

  document.querySelectorAll(".review-item").forEach((el, i) => {
    el.classList.toggle("selected", i === idx);
  });

  $("detail-empty").classList.add("hidden");
  $("detail-content").classList.remove("hidden");
  $("detail-img").src = `/api/images/${item.id}/preview`;
  $("detail-filename").textContent = item.file_name;
  $("detail-ai-info").textContent = `${catLabel(item.final_category || item.ai_category)} · ${
    item.ai_subcategory || "–"
  } (${Math.round((item.ai_confidence || 0) * 100)} %) ${item.reviewed_manually ? "· Manuell geprüft" : ""}`;
  const kwContainer = $("detail-keywords");
  kwContainer.innerHTML = "";
  const kws = parseKeywords(item.ai_keywords);
  if (kws.length) {
    kws.forEach((k) => {
      const span = document.createElement("span");
      span.className = "mini-tag";
      span.textContent = k;
      kwContainer.appendChild(span);
    });
  } else {
    kwContainer.textContent = "–";
  }
  $("detail-description").textContent = item.ai_description || "–";
  $("detail-reason").textContent = item.ai_reason || item.error_message || "–";

  const exifParts = [];
  if (item.exif_date) exifParts.push(`Aufnahme: ${item.exif_date}`);
  if (item.camera_model) exifParts.push(`Kamera: ${item.camera_model}`);
  if (item.width && item.height) exifParts.push(`${item.width}×${item.height} px`);
  if (item.has_gps) exifParts.push("GPS vorhanden");
  $("detail-exif").textContent = exifParts.join(" · ") || "Keine EXIF-Daten";
  $("detail-source").textContent = item.source_path;
  $("detail-target").textContent = item.target_path || "(Noch keine Kopie angelegt)";
}

async function decideCurrent(category) {
  if (selectedIndex < 0 || selectedIndex >= reviewItems.length) return;
  const item = reviewItems[selectedIndex];
  try {
    const res = await api(`/api/images/${item.id}/review`, {
      method: "POST",
      body: JSON.stringify({ category, copy_now: true }),
    });
    showToast(`„${item.file_name}“ → ${catLabel(category)}`);
    if (activeFilter === "review" && category !== "review") {
      reviewItems.splice(selectedIndex, 1);
      renderReviewList();
      if (reviewItems.length > 0) {
        selectReviewIndex(Math.min(selectedIndex, reviewItems.length - 1));
      } else {
        selectedIndex = -1;
        $("detail-empty").classList.remove("hidden");
        $("detail-content").classList.add("hidden");
      }
    } else {
      reviewItems[selectedIndex] = res.image;
      renderReviewList();
      selectReviewIndex(selectedIndex);
    }
    updateReviewCardState(res.stats.review ?? 0);
  } catch (err) {
    showToast(err.message, true);
  }
}

document.querySelectorAll("[data-decide]").forEach((btn) => {
  btn.addEventListener("click", () => decideCurrent(btn.dataset.decide));
});

document.querySelectorAll("#review-filters .chip").forEach((chip) => {
  chip.addEventListener("click", () => {
    document.querySelectorAll("#review-filters .chip").forEach((c) => c.classList.remove("active"));
    chip.classList.add("active");
    activeFilter = chip.dataset.filter;
    selectedIndex = 0;
    loadReviewList();
  });
});

$("btn-refresh-review").addEventListener("click", loadReviewList);
$("review-search").addEventListener("keydown", (e) => {
  if (e.key === "Enter") loadReviewList();
});

// Tastatur-Shortcuts im Review-Tab
document.addEventListener("keydown", (e) => {
  if (!$("tab-review").classList.contains("active")) return;
  if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName)) return;
  if (e.key === "1") decideCurrent("wichtig");
  else if (e.key === "2") decideCurrent("unwichtig");
  else if (e.key === "3") decideCurrent("review");
  else if (e.key.toLowerCase() === "s") decideCurrent("skip");
  else if (e.key === "ArrowRight" || e.key === "ArrowDown") {
    e.preventDefault();
    selectReviewIndex(Math.min(selectedIndex + 1, reviewItems.length - 1));
  } else if (e.key === "ArrowLeft" || e.key === "ArrowUp") {
    e.preventDefault();
    selectReviewIndex(Math.max(selectedIndex - 1, 0));
  }
});

// --- Einstellungen & Strata-Modelle ---
async function loadConfig() {
  const data = await api("/api/config");
  currentConfig = data.config;
  const c = currentConfig;

  $("dash-source-dir").value = c.source_dir || "";
  $("cfg-target-dir").value = c.target_dir || "";
  $("cfg-video-target-dir").value = c.video_target_dir || "";
  $("cfg-cat-wichtig").value = c.category_names?.wichtig || "Wichtig";
  $("cfg-cat-unwichtig").value = c.category_names?.unwichtig || "Unwichtig";
  $("cfg-cat-review").value = c.category_names?.review || "Review";

  $("cfg-strata-url").value = c.strata_base_url || "http://127.0.0.1:8080/v1";
  $("cfg-strata-api-key").value = c.strata_api_key || "";
  $("cfg-model-manual").value = c.model_name || "";

  $("cfg-folder-pattern").value = c.folder_pattern || "{category}/{year}";
  $("cfg-filename-pattern").value = c.filename_pattern || "{date}_{category}_{tag}_{orig}.{ext}";
  $("cfg-video-folder-pattern").value = c.video_folder_pattern ?? "{year}";
  $("cfg-video-filename-pattern").value = c.video_filename_pattern || "{date}_{orig}.{ext}";

  $("cfg-copy-mode").value = c.copy_mode || "direct";
  $("cfg-threshold").value = c.confidence_threshold ?? 0.75;
  $("val-threshold").textContent = Number(c.confidence_threshold ?? 0.75).toFixed(2);
  $("cfg-max-dim").value = String(c.analysis_max_dimension || 1024);

  $("cfg-copy-review").checked = Boolean(c.copy_review_to_folder);
  $("cfg-skip-duplicates").checked = Boolean(c.skip_duplicates);
  $("cfg-use-metadata").checked = Boolean(c.use_metadata_hints);
  $("cfg-auto-screenshots").checked = Boolean(c.auto_classify_obvious_screenshots);
  $("cfg-embed-metadata").checked = c.embed_metadata_in_copies !== false;
  $("cfg-include-cat-kw").checked = c.include_category_as_keyword !== false;
  $("cfg-include-videos").checked = c.include_videos !== false;
  if ($("cfg-auto-rotate")) $("cfg-auto-rotate").checked = c.auto_rotate_missing_exif !== false;

  const etBadge = $("exiftool-status-badge");
  if (etBadge && data.exiftool) {
    if (data.exiftool.available) {
      etBadge.className = "badge badge-good";
      etBadge.textContent = `ExifTool ${data.exiftool.version || "aktiv"}`;
    } else {
      etBadge.className = "badge badge-warn";
      etBadge.textContent = "ExifTool nicht gefunden";
    }
  }

  $("cfg-important-examples").value = c.important_examples || "";
  $("cfg-unimportant-examples").value = c.unimportant_examples || "";

  if ($("cfg-face-min-cluster")) {
    $("cfg-face-min-cluster").value = String(c.face_min_cluster_size ?? 8);
    $("cfg-face-match-thresh").value = String(c.face_match_threshold ?? 0.58);
    $("cfg-face-suggest-thresh").value = String(c.face_suggest_threshold ?? 0.45);
    $("cfg-face-min-size").value = String(c.face_min_size_px ?? 48);
    $("cfg-face-use-gpu").checked = c.face_use_gpu !== false;
  }

  renderPreviews(data.previews);
  await loadStrataModels(false);
}

function renderPreviews(previews) {
  if (!previews) return;
  $("preview-wichtig").textContent = previews.wichtig || "–";
  $("preview-unwichtig").textContent = previews.unwichtig || "–";
  $("preview-review").textContent = previews.review || "–";
  if ($("preview-video")) $("preview-video").textContent = previews.video || "–";
}

async function updateLivePreview() {
  try {
    const previews = await api("/api/preview-pattern", {
      method: "POST",
      body: JSON.stringify({
        folder_pattern: $("cfg-folder-pattern").value,
        filename_pattern: $("cfg-filename-pattern").value,
        video_folder_pattern: $("cfg-video-folder-pattern").value,
        video_filename_pattern: $("cfg-video-filename-pattern").value,
        category_names: {
          wichtig: $("cfg-cat-wichtig").value || "Wichtig",
          unwichtig: $("cfg-cat-unwichtig").value || "Unwichtig",
          review: $("cfg-cat-review").value || "Review",
        },
      }),
    });
    renderPreviews(previews);
  } catch {}
}

async function loadStrataModels(notify = true) {
  const baseUrl = $("cfg-strata-url").value.trim();
  const apiKey = $("cfg-strata-api-key").value.trim();
  const pill = $("strata-pill");
  const resultEl = $("strata-test-result");
  const select = $("cfg-model-select");
  const currentModel = $("cfg-model-manual").value.trim();

  try {
    const qs = new URLSearchParams({ base_url: baseUrl, api_key: apiKey });
    const data = await api(`/api/strata/models?${qs.toString()}`);
    if (data.connected) {
      const models = data.models || [];
      select.innerHTML = '<option value="">(Automatisch erstes verfügbares Modell wählen)</option>';
      models.forEach((m) => {
        const opt = document.createElement("option");
        opt.value = m.id;
        opt.textContent = m.id;
        if (m.id === currentModel) opt.selected = true;
        select.appendChild(opt);
      });
      pill.className = "pill pill-ok";
      pill.textContent = `KI-API: ${models.length} Modell(e)`;
      resultEl.textContent = `Verbunden mit ${data.base_url} (${models.length} Modelle verfügbar).`;
      if (notify) showToast(`${models.length} Modell(e) vom lokalen API-Server geladen.`);
    } else {
      pill.className = "pill pill-err";
      pill.textContent = "KI-API: nicht erreichbar";
      resultEl.textContent = `Lokaler API-Server nicht erreichbar: ${data.error || "Bitte lokalen KI-Server starten."}`;
      if (notify) showToast("Lokaler API-Server nicht erreichbar.", true);
    }
  } catch (err) {
    pill.className = "pill pill-err";
    pill.textContent = "KI-API: Fehler";
    resultEl.textContent = err.message;
    if (notify) showToast(err.message, true);
  }
}

$("cfg-model-select").addEventListener("change", (e) => {
  $("cfg-model-manual").value = e.target.value;
});

$("btn-load-models").addEventListener("click", () => loadStrataModels(true));

$("cfg-threshold").addEventListener("input", (e) => {
  $("val-threshold").textContent = Number(e.target.value).toFixed(2);
});

[
  "cfg-folder-pattern",
  "cfg-filename-pattern",
  "cfg-video-folder-pattern",
  "cfg-video-filename-pattern",
  "cfg-cat-wichtig",
  "cfg-cat-unwichtig",
  "cfg-cat-review",
].forEach((id) => $(id).addEventListener("input", updateLivePreview));

document.querySelectorAll("[data-folder-preset]").forEach((btn) => {
  btn.addEventListener("click", () => {
    $("cfg-folder-pattern").value = btn.dataset.folderPreset;
    updateLivePreview();
  });
});

document.querySelectorAll("[data-file-preset]").forEach((btn) => {
  btn.addEventListener("click", () => {
    $("cfg-filename-pattern").value = btn.dataset.filePreset;
    updateLivePreview();
  });
});

document.querySelectorAll("[data-video-folder-preset]").forEach((btn) => {
  btn.addEventListener("click", () => {
    $("cfg-video-folder-pattern").value = btn.dataset.videoFolderPreset;
    updateLivePreview();
  });
});

document.querySelectorAll("[data-video-file-preset]").forEach((btn) => {
  btn.addEventListener("click", () => {
    $("cfg-video-filename-pattern").value = btn.dataset.videoFilePreset;
    updateLivePreview();
  });
});

document.querySelectorAll("[data-pick]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    const targetInput = $(btn.dataset.pick);
    try {
      const data = await api("/api/pick-folder", {
        method: "POST",
        body: JSON.stringify({
          title:
            btn.dataset.pick === "cfg-video-target-dir"
              ? "Separaten Video-Zielordner wählen"
              : "Zielordner wählen",
          initial_dir: targetInput.value,
        }),
      });
      if (data.path) targetInput.value = data.path;
    } catch (err) {
      showToast(err.message, true);
    }
  });
});

$("settings-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const payload = {
    ...(currentConfig || {}),
    source_dir: $("dash-source-dir").value.trim() || (currentConfig?.source_dir || ""),
    target_dir: $("cfg-target-dir").value.trim(),
    video_target_dir: $("cfg-video-target-dir").value.trim(),
    category_names: {
      wichtig: $("cfg-cat-wichtig").value.trim() || "Wichtig",
      unwichtig: $("cfg-cat-unwichtig").value.trim() || "Unwichtig",
      review: $("cfg-cat-review").value.trim() || "Review",
    },
    strata_base_url: $("cfg-strata-url").value.trim(),
    strata_api_key: $("cfg-strata-api-key").value.trim(),
    model_name: $("cfg-model-manual").value.trim(),
    folder_pattern: $("cfg-folder-pattern").value.trim() || "{category}/{year}",
    filename_pattern: $("cfg-filename-pattern").value.trim() || "{date}_{category}_{tag}_{orig}.{ext}",
    video_folder_pattern: $("cfg-video-folder-pattern").value.trim(),
    video_filename_pattern: $("cfg-video-filename-pattern").value.trim() || "{date}_{orig}.{ext}",
    copy_mode: $("cfg-copy-mode").value,
    confidence_threshold: Number($("cfg-threshold").value),
    analysis_max_dimension: Number($("cfg-max-dim").value),
    copy_review_to_folder: $("cfg-copy-review").checked,
    skip_duplicates: $("cfg-skip-duplicates").checked,
    use_metadata_hints: $("cfg-use-metadata").checked,
    auto_classify_obvious_screenshots: $("cfg-auto-screenshots").checked,
    embed_metadata_in_copies: $("cfg-embed-metadata").checked,
    include_category_as_keyword: $("cfg-include-cat-kw").checked,
    include_videos: $("cfg-include-videos").checked,
    auto_rotate_missing_exif: $("cfg-auto-rotate") ? $("cfg-auto-rotate").checked : true,
    important_examples: $("cfg-important-examples").value.trim(),
    unimportant_examples: $("cfg-unimportant-examples").value.trim(),
    face_min_cluster_size: Math.max(2, Number($("cfg-face-min-cluster").value) || 8),
    face_match_threshold: Number($("cfg-face-match-thresh").value) || 0.58,
    face_suggest_threshold: Number($("cfg-face-suggest-thresh").value) || 0.45,
    face_min_size_px: Math.max(24, Number($("cfg-face-min-size").value) || 48),
    face_use_gpu: $("cfg-face-use-gpu").checked,
  };

  try {
    const res = await api("/api/config", {
      method: "PUT",
      body: JSON.stringify(payload),
    });
    currentConfig = res.config;
    $("dash-source-dir").value = currentConfig.source_dir || "";
    renderPreviews(res.previews);
    showToast("Einstellungen gespeichert.");
  } catch (err) {
    showToast(err.message, true);
  }
});

// --- Suche & Tag-Editor ---
function hasActiveSearchCriteria() {
  const q = $("search-input").value.trim();
  const category = $("search-category").value;
  const year = $("search-year").value;
  return Boolean(q || (category && category !== "all") || year || activeSearchTag);
}

function renderSearchEmptyPrompt() {
  closeSearchLightbox();
  searchItems = [];
  searchTotal = 0;
  inspectedItem = null;
  document.querySelector(".search-layout").classList.remove("with-inspector");
  $("search-inspector").classList.add("hidden");
  $("search-load-sentinel").classList.add("hidden");

  const imgCount = searchTotals.images || 0;
  const vidCount = searchTotals.videos || 0;
  $("search-summary").textContent = `Archivbestand: ${imgCount} Bilder und ${vidCount} Videos`;
  $("search-grid").innerHTML =
    `<div class="empty-state card">` +
    `<strong>Insgesamt ${imgCount} Bilder und ${vidCount} Videos im Archiv vorhanden.</strong><br /><br />` +
    `<span class="muted">Nutze das Suchfeld oder wähle eine Kategorie, ein Jahr oder ein Schlagwort aus, um passende Ergebnisse anzuzeigen.</span>` +
    `</div>`;
}

async function loadSearchFacets() {
  try {
    const data = await api("/api/search/facets");
    searchTotals = {
      images: data.total_images ?? 0,
      videos: data.total_videos ?? 0,
    };
    const yearSel = $("search-year");
    const prevYear = yearSel.value;
    yearSel.innerHTML = '<option value="">Alle Jahre</option>';
    (data.years || []).forEach((y) => {
      const opt = document.createElement("option");
      opt.value = y.year;
      opt.textContent = `${y.year} (${y.count})`;
      if (y.year === prevYear) opt.selected = true;
      yearSel.appendChild(opt);
    });

    const cloud = $("search-tag-cloud");
    cloud.innerHTML = "";
    (data.tags || []).forEach((t) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `chip small-chip ${activeSearchTag === t.tag ? "active" : ""}`;
      btn.textContent = `${t.tag} (${t.count})`;
      btn.addEventListener("click", () => {
        activeSearchTag = activeSearchTag === t.tag ? "" : t.tag;
        loadSearchFacets();
        runSearch(true);
      });
      cloud.appendChild(btn);
    });

    if (!hasActiveSearchCriteria()) {
      renderSearchEmptyPrompt();
    }
  } catch {}
}

function updateSearchSummary() {
  const tagNote = activeSearchTag ? ` · Tag: „${activeSearchTag}“` : "";
  const loadedNote = searchTotal > searchItems.length ? ` (${searchItems.length} geladen)` : "";
  $("search-summary").textContent = `${searchTotal} Treffer insgesamt${loadedNote}${tagNote}`;

  const sentinel = $("search-load-sentinel");
  if (searchItems.length < searchTotal) {
    sentinel.textContent = searchLoading ? "Lade weitere Ergebnisse…" : "Nach unten scrollen für weitere Ergebnisse…";
    sentinel.classList.remove("hidden");
  } else if (searchTotal > SEARCH_PAGE_SIZE) {
    sentinel.textContent = `Alle ${searchTotal} Ergebnisse angezeigt.`;
    sentinel.classList.remove("hidden");
  } else {
    sentinel.classList.add("hidden");
  }
}

async function runSearch(reset = true) {
  if (!hasActiveSearchCriteria()) {
    renderSearchEmptyPrompt();
    return;
  }
  if (searchLoading) return;
  if (!reset && searchItems.length >= searchTotal) return;

  searchLoading = true;
  if (reset) {
    searchItems = [];
    searchTotal = 0;
  }
  const q = $("search-input").value.trim();
  const category = $("search-category").value;
  const year = $("search-year").value;
  const offset = reset ? 0 : searchItems.length;
  const params = new URLSearchParams({
    q,
    category,
    year,
    tag: activeSearchTag,
    sort: $("search-sort").value || "date_desc",
    limit: String(SEARCH_PAGE_SIZE),
    offset: String(offset),
  });

  if (!reset) {
    $("search-load-sentinel").textContent = "Lade weitere Ergebnisse…";
    $("search-load-sentinel").classList.remove("hidden");
  }

  try {
    const data = await api(`/api/search?${params.toString()}`);
    const batch = data.items || [];
    searchTotal = data.total ?? 0;
    if (reset) {
      searchItems = batch;
      renderSearchGrid(false);
    } else {
      const startIdx = searchItems.length;
      searchItems = searchItems.concat(batch);
      renderSearchGrid(true, startIdx);
    }
    updateSearchSummary();
  } catch (err) {
    showToast(err.message, true);
  } finally {
    searchLoading = false;
    if (hasActiveSearchCriteria()) updateSearchSummary();
  }
}

function buildPhotoCard(item) {
  const card = document.createElement("div");
  card.className = `photo-card ${inspectedItem && inspectedItem.id === item.id ? "selected" : ""}`;
  card.dataset.itemId = String(item.id);
  card.addEventListener("click", () => openSearchInspector(item));
  card.addEventListener("dblclick", () => {
    openSearchInspector(item);
    openSearchLightbox(item);
  });

  let mediaEl;
  if ((item.final_category || item.ai_category) === "video" && !item.thumbnail_name) {
    mediaEl = document.createElement("div");
    mediaEl.className = "video-thumb-placeholder";
    mediaEl.innerHTML =
      '<svg viewBox="0 0 24 24" width="36" height="36" fill="none" stroke="currentColor" stroke-width="1.8">' +
      '<rect x="2" y="5" width="15" height="14" rx="2"/><polygon points="17 9 22 6 22 18 17 15"/></svg>' +
      `<span>VIDEO · ${(item.file_ext || "").toUpperCase()}</span>`;
  } else {
    mediaEl = document.createElement("img");
    mediaEl.loading = "lazy";
    if (item.thumbnail_name) {
      const ver = item._rotVer ? `?v=${item._rotVer}` : "";
      mediaEl.src = `/api/thumbnails/${encodeURIComponent(item.thumbnail_name)}${ver}`;
    }
    mediaEl.alt = item.file_name;
  }

  const body = document.createElement("div");
  body.className = "photo-card-body";

  const title = document.createElement("div");
  title.className = "photo-card-title";
  title.textContent = item.file_name;
  title.title = item.file_name;

  const metaRow = document.createElement("div");
  metaRow.className = "review-item-sub";
  const badge = document.createElement("span");
  badge.className = `badge ${badgeClass(item.final_category || item.ai_category)}`;
  badge.textContent = catLabel(item.final_category || item.ai_category);
  const yr = document.createElement("span");
  yr.textContent = (item.exif_date || item.mtime_iso || "").slice(0, 10);
  metaRow.append(badge, yr);

  const tagsDiv = document.createElement("div");
  tagsDiv.className = "photo-card-tags";
  parseKeywords(item.ai_keywords)
    .slice(0, 4)
    .forEach((kw) => {
      const t = document.createElement("span");
      t.className = "mini-tag";
      t.textContent = kw;
      tagsDiv.appendChild(t);
    });

  body.append(title, metaRow, tagsDiv);
  card.append(mediaEl, body);
  return card;
}

function renderSearchGrid(append = false, startIdx = 0) {
  const grid = $("search-grid");
  if (!searchItems.length) {
    grid.innerHTML = '<div class="empty-state card">Keine passenden Bilder oder Videos gefunden.</div>';
    return;
  }
  if (!append) {
    grid.innerHTML = "";
    searchItems.forEach((item) => grid.appendChild(buildPhotoCard(item)));
  } else {
    for (let i = startIdx; i < searchItems.length; i++) {
      grid.appendChild(buildPhotoCard(searchItems[i]));
    }
  }
}

// Automatisches Nachladen am Seitenende (Infinite Scroll)
const searchObserver = new IntersectionObserver(
  (entries) => {
    if (entries.some((e) => e.isIntersecting) && hasActiveSearchCriteria() && searchItems.length < searchTotal) {
      runSearch(false);
    }
  },
  { rootMargin: "250px" }
);
searchObserver.observe($("search-load-sentinel"));

function openSearchInspector(item) {
  inspectedItem = item;
  if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) {
    document.activeElement.blur();
  }
  const isVideo = (item.final_category || item.ai_category) === "video";
  document.querySelector(".search-layout").classList.add("with-inspector");
  $("search-inspector").classList.remove("hidden");
  $("insp-filename").textContent = item.file_name;
  const inspImg = $("insp-img");
  if (isVideo) {
    inspImg.classList.add("hidden");
  } else {
    inspImg.classList.remove("hidden");
    const ver = item._rotVer ? `?v=${item._rotVer}` : "";
    inspImg.src = `/api/images/${item.id}/preview${ver}`;
  }
  const canRotate = !isVideo && Boolean(item.target_path);
  if ($("btn-insp-fullscreen")) $("btn-insp-fullscreen").disabled = isVideo;
  if ($("btn-insp-rot-left")) $("btn-insp-rot-left").disabled = !canRotate;
  if ($("btn-insp-rot-right")) $("btn-insp-rot-right").disabled = !canRotate;
  $("insp-keywords").value = isVideo ? "" : parseKeywords(item.ai_keywords).join(", ");
  $("insp-keywords").disabled = isVideo;
  $("insp-description").value = isVideo ? "" : (item.ai_description || item.ai_reason || "");
  $("insp-description").disabled = isVideo;
  $("btn-insp-save").disabled = isVideo;
  const xmpBadge = $("insp-xmp-badge");
  if (isVideo) {
    xmpBadge.className = "badge badge-info";
    xmpBadge.textContent = "Video (ohne Schlagworte)";
  } else if (item.tags_written) {
    xmpBadge.className = "badge badge-good";
    xmpBadge.textContent = "XMP/IPTC eingebettet";
  } else {
    xmpBadge.className = "badge badge-muted";
    xmpBadge.textContent = "Nur in DB";
  }
  const parts = [];
  const loc = [item.geo_city, item.geo_country].filter(Boolean).join(", ");
  if (loc) parts.push(`📍 ${loc}`);
  if (item.exif_date) parts.push(item.exif_date);
  if (item.camera_model) parts.push(item.camera_model);
  if (item.width && item.height) parts.push(`${item.width}×${item.height}`);
  $("insp-meta").textContent = parts.join(" · ");
  $("insp-path").textContent = item.target_path || item.source_path;
  renderSearchGrid();
}

$("btn-insp-close").addEventListener("click", () => {
  inspectedItem = null;
  document.querySelector(".search-layout").classList.remove("with-inspector");
  $("search-inspector").classList.add("hidden");
  renderSearchGrid();
});

$("btn-insp-reveal").addEventListener("click", async () => {
  if (!inspectedItem) return;
  try {
    await api(`/api/images/${inspectedItem.id}/reveal`, { method: "POST" });
  } catch (err) {
    showToast(err.message, true);
  }
});

let searchRotating = false;
let lightboxOpen = false;

function renderSearchLightbox(item) {
  if (!item) return;
  const isVideo = (item.final_category || item.ai_category) === "video";
  const idx = searchItems.findIndex((x) => x.id === item.id);
  const totalDisp = searchTotal || searchItems.length;
  $("lb-title").textContent = item.file_name || "–";
  $("lb-counter").textContent = idx >= 0 ? `${idx + 1} / ${totalDisp}` : `– / ${totalDisp}`;

  const metaParts = [];
  const loc = [item.geo_city, item.geo_country].filter(Boolean).join(", ");
  if (loc) metaParts.push(`📍 ${loc}`);
  if (item.exif_date) metaParts.push(item.exif_date);
  if (item.camera_model) metaParts.push(item.camera_model);
  if (item.width && item.height) metaParts.push(`${item.width}×${item.height}`);
  $("lb-meta").textContent = metaParts.join(" · ");

  const lbImg = $("lb-img");
  const lbVidNote = $("lb-video-note");
  if (isVideo) {
    lbImg.classList.add("hidden");
    lbImg.src = "";
    lbVidNote.classList.remove("hidden");
  } else {
    lbVidNote.classList.add("hidden");
    lbImg.classList.remove("hidden");
    const ver = item._rotVer ? `?v=${item._rotVer}` : "";
    lbImg.src = `/api/images/${item.id}/preview${ver}`;
  }

  const canRotate = !isVideo && Boolean(item.target_path);
  $("btn-lb-rot-left").disabled = !canRotate;
  $("btn-lb-rot-right").disabled = !canRotate;
  $("btn-lb-prev").disabled = idx <= 0;
  $("btn-lb-next").disabled = idx < 0 || (idx + 1 >= searchItems.length && searchItems.length >= searchTotal);

  const tagsEl = $("lb-tags");
  tagsEl.innerHTML = "";
  if (!isVideo) {
    parseKeywords(item.ai_keywords).forEach((kw) => {
      const span = document.createElement("span");
      span.className = "mini-tag";
      span.textContent = kw;
      tagsEl.appendChild(span);
    });
  }
  $("lb-desc").textContent = isVideo ? "" : (item.ai_description || item.ai_reason || "");
}

function openSearchLightbox(item = inspectedItem) {
  if (!item) return;
  const isVideo = (item.final_category || item.ai_category) === "video";
  if (isVideo && !lightboxOpen) return;
  if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) {
    document.activeElement.blur();
  }
  lightboxOpen = true;
  $("search-lightbox").classList.remove("hidden");
  document.body.style.overflow = "hidden";
  renderSearchLightbox(item);
}

function closeSearchLightbox() {
  if (!lightboxOpen) return;
  lightboxOpen = false;
  $("search-lightbox").classList.add("hidden");
  $("lb-img").src = "";
  document.body.style.overflow = "";
}

async function navigateSearchItem(delta) {
  if (!inspectedItem) return;
  const idx = searchItems.findIndex((x) => x.id === inspectedItem.id);
  if (idx < 0) return;
  const nextIdx = idx + delta;
  if (nextIdx < 0) return;
  if (nextIdx >= searchItems.length) {
    if (searchItems.length < searchTotal && !searchLoading) {
      await runSearch(false);
    }
    if (nextIdx >= searchItems.length) return;
  }
  const target = searchItems[nextIdx];
  openSearchInspector(target);
  if (lightboxOpen) {
    renderSearchLightbox(target);
  }
  // Nahe am Ende vorab nächste Seite nachladen
  if (searchItems.length - nextIdx <= 5 && searchItems.length < searchTotal && !searchLoading) {
    runSearch(false);
  }
}

async function rotateInspectedImage(degreesCw) {
  if (!inspectedItem || searchRotating) return;
  const isVideo = (inspectedItem.final_category || inspectedItem.ai_category) === "video";
  if (isVideo || !inspectedItem.target_path) return;
  searchRotating = true;
  const btns = [
    $("btn-insp-rot-left"),
    $("btn-insp-rot-right"),
    $("btn-lb-rot-left"),
    $("btn-lb-rot-right"),
  ].filter(Boolean);
  btns.forEach((b) => (b.disabled = true));
  try {
    const res = await api(`/api/images/${inspectedItem.id}/rotate`, {
      method: "POST",
      body: JSON.stringify({ degrees_cw: degreesCw }),
    });
    const updated = { ...(res.image || inspectedItem), _rotVer: Date.now() };
    inspectedItem = updated;
    const idx = searchItems.findIndex((x) => x.id === updated.id);
    if (idx >= 0) searchItems[idx] = updated;
    openSearchInspector(updated);
    if (lightboxOpen) renderSearchLightbox(updated);
    showToast(res.message || "Zielkopie verlustfrei gedreht.");
  } catch (err) {
    showToast(err.message, true);
    btns.forEach((b) => (b.disabled = false));
  } finally {
    searchRotating = false;
  }
}

if ($("btn-insp-rot-left")) {
  $("btn-insp-rot-left").addEventListener("click", () => rotateInspectedImage(270));
}
if ($("btn-insp-rot-right")) {
  $("btn-insp-rot-right").addEventListener("click", () => rotateInspectedImage(90));
}
if ($("btn-insp-fullscreen")) {
  $("btn-insp-fullscreen").addEventListener("click", () => openSearchLightbox());
}
if ($("insp-img")) {
  $("insp-img").addEventListener("click", () => openSearchLightbox());
}
if ($("btn-lb-close")) {
  $("btn-lb-close").addEventListener("click", closeSearchLightbox);
}
if ($("btn-lb-rot-left")) {
  $("btn-lb-rot-left").addEventListener("click", () => rotateInspectedImage(270));
}
if ($("btn-lb-rot-right")) {
  $("btn-lb-rot-right").addEventListener("click", () => rotateInspectedImage(90));
}
if ($("btn-lb-prev")) {
  $("btn-lb-prev").addEventListener("click", () => navigateSearchItem(-1));
}
if ($("btn-lb-next")) {
  $("btn-lb-next").addEventListener("click", () => navigateSearchItem(1));
}
if ($("btn-lb-reveal")) {
  $("btn-lb-reveal").addEventListener("click", () => $("btn-insp-reveal").click());
}
if ($("lb-stage")) {
  $("lb-stage").addEventListener("click", (e) => {
    if (e.target === $("lb-stage")) closeSearchLightbox();
  });
}

// Tastatur-Shortcuts in der Schlagwortsuche (Inspektor & Vollbild)
document.addEventListener("keydown", (e) => {
  if (!$("tab-search").classList.contains("active") || !inspectedItem) return;
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) return;

  const k = e.key.toLowerCase();
  if (k === "f" || e.code === "Space") {
    e.preventDefault();
    if (lightboxOpen) closeSearchLightbox();
    else openSearchLightbox();
  } else if (k === "l") {
    e.preventDefault();
    rotateInspectedImage(270);
  } else if (k === "r") {
    e.preventDefault();
    rotateInspectedImage(90);
  } else if (e.key === "ArrowRight") {
    e.preventDefault();
    navigateSearchItem(1);
  } else if (e.key === "ArrowLeft") {
    e.preventDefault();
    navigateSearchItem(-1);
  } else if (e.key === "Escape") {
    e.preventDefault();
    if (lightboxOpen) closeSearchLightbox();
    else $("btn-insp-close").click();
  }
});

$("btn-insp-save").addEventListener("click", async () => {
  if (!inspectedItem) return;
  const kws = $("insp-keywords")
    .value.split(/[,;]+/)
    .map((s) => s.trim())
    .filter(Boolean);
  const desc = $("insp-description").value.trim();
  try {
    const res = await api(`/api/images/${inspectedItem.id}/tags`, {
      method: "POST",
      body: JSON.stringify({ keywords: kws, description: desc, write_to_copy: true }),
    });
    inspectedItem = res.image;
    const idx = searchItems.findIndex((x) => x.id === inspectedItem.id);
    if (idx >= 0) searchItems[idx] = inspectedItem;
    openSearchInspector(inspectedItem);
    loadSearchFacets();
    showToast(
      res.tags_written
        ? "Schlagworte in DB & Bildkopie (XMP/IPTC) gespeichert."
        : "Schlagworte in DB gespeichert."
    );
  } catch (err) {
    showToast(err.message, true);
  }
});

let searchDebounce = null;
$("search-input").addEventListener("input", () => {
  clearTimeout(searchDebounce);
  searchDebounce = setTimeout(() => runSearch(true), 250);
});
$("search-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter") runSearch(true);
});
$("search-category").addEventListener("change", () => runSearch(true));
$("search-year").addEventListener("change", () => runSearch(true));
$("search-sort").addEventListener("change", () => runSearch(true));
$("btn-search-go").addEventListener("click", () => runSearch(true));
$("btn-search-clear").addEventListener("click", () => {
  $("search-input").value = "";
  $("search-category").value = "all";
  $("search-year").value = "";
  $("search-sort").value = "date_desc";
  activeSearchTag = "";
  loadSearchFacets();
  renderSearchEmptyPrompt();
});

// --- Kartensuche (100 % Offline: GeoJSON-Standard + automatisches PMTiles-Upgrade) ---
let mapConfig = null;
let mapEngine = null; // "leaflet" | "maplibre"
let leafletMap = null;
let leafletCluster = null;
let maplibreMap = null;
let pmtilesProtocolRegistered = false;
let mapItemsCache = [];
let inspectedMapItem = null;

function openMapInspector(item) {
  inspectedMapItem = item;
  $("map-layout").classList.add("with-inspector");
  $("map-inspector").classList.remove("hidden");
  $("map-insp-title").textContent = item.file_name || "–";
  $("map-insp-img").src = `/api/images/${item.id}/preview`;

  const cat = item.final_category || item.ai_category;
  const catBadge = $("map-insp-cat");
  catBadge.className = `badge ${badgeClass(cat)}`;
  catBadge.textContent = catLabel(cat);

  const loc = [item.geo_city, item.geo_country].filter(Boolean).join(", ");
  $("map-insp-location").textContent = loc ? `Standort: ${loc}` : "Standort: GPS-Koordinaten";
  $("map-insp-coords").textContent =
    item.gps_lat != null && item.gps_lon != null
      ? `${Number(item.gps_lat).toFixed(5)}, ${Number(item.gps_lon).toFixed(5)}`
      : "";

  const metaParts = [];
  if (item.exif_date) metaParts.push(item.exif_date);
  if (item.camera_model) metaParts.push(item.camera_model);
  if (item.width && item.height) metaParts.push(`${item.width}×${item.height}`);
  $("map-insp-meta").textContent = metaParts.join(" · ");

  const tagsEl = $("map-insp-tags");
  tagsEl.innerHTML = "";
  parseKeywords(item.ai_keywords).forEach((kw) => {
    const span = document.createElement("span");
    span.className = "mini-tag";
    span.textContent = kw;
    tagsEl.appendChild(span);
  });

  $("map-insp-desc").textContent = item.ai_description || item.ai_reason || "";
  $("map-insp-path").textContent = item.target_path || item.source_path || "";

  if (leafletMap) setTimeout(() => leafletMap.invalidateSize(), 120);
  if (maplibreMap) setTimeout(() => maplibreMap.resize(), 120);
}

$("btn-map-insp-close").addEventListener("click", () => {
  inspectedMapItem = null;
  $("map-layout").classList.remove("with-inspector");
  $("map-inspector").classList.add("hidden");
  if (leafletMap) setTimeout(() => leafletMap.invalidateSize(), 120);
  if (maplibreMap) setTimeout(() => maplibreMap.resize(), 120);
});

$("btn-map-insp-reveal").addEventListener("click", async () => {
  if (!inspectedMapItem) return;
  try {
    await api(`/api/images/${inspectedMapItem.id}/reveal`, { method: "POST" });
  } catch (err) {
    showToast(err.message, true);
  }
});

async function ensureMapInitialized() {
  if (!mapConfig) {
    mapConfig = await api("/api/map/config");
  }
  const modeBadge = $("map-mode-badge");
  const hintEl = $("map-pmtiles-hint");

  if (mapConfig.mode === "pmtiles" && window.maplibregl && window.pmtiles) {
    modeBadge.className = "badge badge-good";
    modeBadge.textContent = `Offline-OSM (PMTiles: ${mapConfig.pmtiles_name})`;
    hintEl.textContent = `Lokale Vektorkarte aktiv aus data/maps/${mapConfig.pmtiles_name}`;

    if (mapEngine !== "maplibre") {
      mapEngine = "maplibre";
      if (!pmtilesProtocolRegistered) {
        const protocol = new window.pmtiles.Protocol();
        window.maplibregl.addProtocol("pmtiles", protocol.tile);
        pmtilesProtocolRegistered = true;
      }
      const absUrl = `${window.location.origin}${mapConfig.pmtiles_url}`;
      maplibreMap = new window.maplibregl.Map({
        container: "map-canvas",
        center: [10.4, 50.8],
        zoom: 4,
        attributionControl: false,
        style: {
          version: 8,
          sources: {
            osm: {
              type: "vector",
              url: `pmtiles://${absUrl}`,
            },
            photos: {
              type: "geojson",
              data: { type: "FeatureCollection", features: [] },
              cluster: true,
              clusterMaxZoom: 13,
              clusterRadius: 48,
            },
          },
          layers: [
            { id: "bg", type: "background", paint: { "background-color": "#0b1220" } },
            { id: "earth", type: "fill", source: "osm", "source-layer": "earth", paint: { "fill-color": "#162032" } },
            { id: "water", type: "fill", source: "osm", "source-layer": "water", paint: { "fill-color": "#0b1220" } },
            { id: "landuse", type: "fill", source: "osm", "source-layer": "landuse", paint: { "fill-color": "#1a2940", "fill-opacity": 0.5 } },
            { id: "roads", type: "line", source: "osm", "source-layer": "roads", paint: { "line-color": "#334155", "line-width": 1.1 } },
            { id: "boundaries", type: "line", source: "osm", "source-layer": "boundaries", paint: { "line-color": "#475569", "line-width": 1 } },
            {
              id: "photo-clusters",
              type: "circle",
              source: "photos",
              filter: ["has", "point_count"],
              paint: {
                "circle-color": "#3b82f6",
                "circle-radius": ["step", ["get", "point_count"], 18, 10, 22, 50, 26],
                "circle-stroke-width": 3,
                "circle-stroke-color": "#93c5fd",
              },
            },
            {
              id: "photo-cluster-count",
              type: "symbol",
              source: "photos",
              filter: ["has", "point_count"],
              layout: {
                "text-field": "{point_count_abbreviated}",
                "text-size": 13,
              },
              paint: { "text-color": "#ffffff" },
            },
            {
              id: "photo-points",
              type: "circle",
              source: "photos",
              filter: ["!", ["has", "point_count"]],
              paint: {
                "circle-color": "#0ea5e9",
                "circle-radius": 8,
                "circle-stroke-width": 2.5,
                "circle-stroke-color": "#ffffff",
              },
            },
          ],
        },
      });
      maplibreMap.addControl(new window.maplibregl.NavigationControl(), "top-left");
      maplibreMap.on("click", "photo-clusters", (e) => {
        const feats = maplibreMap.queryRenderedFeatures(e.point, { layers: ["photo-clusters"] });
        if (!feats.length) return;
        const clusterId = feats[0].properties.cluster_id;
        maplibreMap.getSource("photos").getClusterExpansionZoom(clusterId, (err, zoom) => {
          if (err) return;
          maplibreMap.easeTo({ center: feats[0].geometry.coordinates, zoom });
        });
      });
      maplibreMap.on("click", "photo-points", (e) => {
        const feat = e.features?.[0];
        if (!feat) return;
        const item = mapItemsCache.find((x) => x.id === Number(feat.properties.id));
        if (item) openMapInspector(item);
      });
      maplibreMap.on("mouseenter", "photo-points", () => {
        maplibreMap.getCanvas().style.cursor = "pointer";
      });
      maplibreMap.on("mouseleave", "photo-points", () => {
        maplibreMap.getCanvas().style.cursor = "";
      });
    }
    setTimeout(() => maplibreMap && maplibreMap.resize(), 120);
    return;
  }

  // Standard: 100 % Offline-Weltkarte (Leaflet + Natural Earth GeoJSON)
  modeBadge.className = "badge badge-info";
  modeBadge.textContent = "Offline-Weltkarte (GeoJSON)";
  hintEl.textContent = "Tipp: Lege für Straßen-Details optional eine lokale OSM-.pmtiles-Datei in data/maps/ ab.";

  if (mapEngine !== "leaflet") {
    mapEngine = "leaflet";
    leafletMap = window.L.map("map-canvas", {
      center: [49.5, 10.5],
      zoom: 4,
      minZoom: 2,
      maxZoom: 12,
      attributionControl: false,
      worldCopyJump: true,
    });

    try {
      const geoRes = await fetch(mapConfig.geojson_url);
      const geoData = await geoRes.json();
      window.L.geoJSON(geoData, {
        style: () => ({
          fillColor: "#1e293b",
          fillOpacity: 0.95,
          color: "#475569",
          weight: 1,
        }),
        onEachFeature: (feature, layer) => {
          const name = feature.properties?.name || "";
          if (name) {
            layer.bindTooltip(name, { sticky: true, className: "country-tooltip" });
          }
          layer.on("mouseover", () => layer.setStyle({ fillColor: "#28364e" }));
          layer.on("mouseout", () => layer.setStyle({ fillColor: "#1e293b" }));
        },
      }).addTo(leafletMap);
    } catch {}

    leafletCluster = window.L.markerClusterGroup({
      showCoverageOnHover: false,
      maxClusterRadius: 48,
      iconCreateFunction: (cluster) =>
        window.L.divIcon({
          html: `<div class="picscan-cluster">${cluster.getChildCount()}</div>`,
          className: "",
          iconSize: [44, 44],
        }),
    });
    leafletMap.addLayer(leafletCluster);
  }
  setTimeout(() => leafletMap && leafletMap.invalidateSize(), 120);
}

async function initAndLoadMap() {
  try {
    await ensureMapInitialized();
    const params = new URLSearchParams({
      category: $("map-category").value,
      year: $("map-year").value,
      country: $("map-country").value,
    });
    const data = await api(`/api/map/items?${params.toString()}`);
    mapItemsCache = data.items || [];

    // Filter-Dropdowns aktualisieren
    const yrSel = $("map-year");
    const prevYr = yrSel.value;
    yrSel.innerHTML = '<option value="">Alle Jahre</option>';
    (data.years || []).forEach((y) => {
      const opt = document.createElement("option");
      opt.value = y.year;
      opt.textContent = `${y.year} (${y.count})`;
      if (y.year === prevYr) opt.selected = true;
      yrSel.appendChild(opt);
    });

    const cSel = $("map-country");
    const prevC = cSel.value;
    cSel.innerHTML = '<option value="">Alle Länder</option>';
    (data.countries || []).forEach((c) => {
      const opt = document.createElement("option");
      opt.value = c.country;
      opt.textContent = `${c.country} (${c.count})`;
      if (c.country === prevC) opt.selected = true;
      cSel.appendChild(opt);
    });

    if (data.total_with_gps === 0) {
      $("map-summary").textContent =
        `Noch keine Fotos mit GPS-Daten im Zielarchiv (${data.total_archive} archivierte Dateien). ` +
        `Nutze im Dashboard „Zielordner katalogisieren & ergänzen“, um fehlende Geodaten nachzutragen.`;
    } else {
      $("map-summary").textContent =
        `${data.total_filtered} von ${data.total_with_gps} Fotos mit GPS angezeigt (${data.total_archive} Dateien im Gesamtarchiv)`;
    }

    if (mapEngine === "leaflet" && leafletCluster) {
      leafletCluster.clearLayers();
      const bounds = [];
      mapItemsCache.forEach((item) => {
        const lat = Number(item.gps_lat);
        const lon = Number(item.gps_lon);
        if (Number.isNaN(lat) || Number.isNaN(lon)) return;
        bounds.push([lat, lon]);
        const thumbUrl = item.thumbnail_name
          ? `/api/thumbnails/${encodeURIComponent(item.thumbnail_name)}`
          : "";
        const icon = window.L.divIcon({
          html: `<div class="picscan-pin">${thumbUrl ? `<img src="${thumbUrl}" alt="" />` : "📷"}</div>`,
          className: "",
          iconSize: [40, 40],
          iconAnchor: [20, 20],
        });
        const marker = window.L.marker([lat, lon], { icon });
        const loc = [item.geo_city, item.geo_country].filter(Boolean).join(", ");
        marker.bindTooltip(loc ? `${item.file_name} (${loc})` : item.file_name, {
          className: "country-tooltip",
        });
        marker.on("click", () => openMapInspector(item));
        leafletCluster.addLayer(marker);
      });
      if (bounds.length > 0) {
        leafletMap.fitBounds(bounds, { padding: [45, 45], maxZoom: 10 });
      }
    } else if (mapEngine === "maplibre" && maplibreMap) {
      const fc = {
        type: "FeatureCollection",
        features: mapItemsCache.map((item) => ({
          type: "Feature",
          properties: { id: item.id, name: item.file_name },
          geometry: { type: "Point", coordinates: [Number(item.gps_lon), Number(item.gps_lat)] },
        })),
      };
      const applyData = () => {
        const src = maplibreMap.getSource("photos");
        if (src) src.setData(fc);
        if (fc.features.length > 0) {
          const b = new window.maplibregl.LngLatBounds();
          fc.features.forEach((f) => b.extend(f.geometry.coordinates));
          maplibreMap.fitBounds(b, { padding: 50, maxZoom: 11 });
        }
      };
      if (maplibreMap.isStyleLoaded()) applyData();
      else maplibreMap.once("load", applyData);
    }
  } catch (err) {
    showToast(err.message, true);
  }
}

$("map-category").addEventListener("change", initAndLoadMap);
$("map-year").addEventListener("change", initAndLoadMap);
$("map-country").addEventListener("change", initAndLoadMap);
$("btn-map-reset").addEventListener("click", () => {
  $("map-category").value = "all";
  $("map-year").value = "";
  $("map-country").value = "";
  initAndLoadMap();
});

// --- Personensuche & Gesichtszuordnung (separater Lauf, rein in picscan.db) ---
const AGE_GROUP_LABELS = {
  baby: "Baby",
  kleinkind: "Kleinkind",
  kind: "Kind",
  teenager: "Teenager",
  erwachsener: "Erwachsener",
  allgemein: "Allgemein",
};

let activePeopleView = "persons";
let personsCache = [];
let selectedPersonIds = new Set();
let personPhotosItems = [];
let personPhotosTotal = 0;
let personPhotosLoading = false;
const PERSON_PHOTOS_PAGE_SIZE = 60;
let inspectedPersonPhoto = null;
let clustersCache = [];
let suggestionsCache = [];
let suggestionIndex = 0;
let modalFaceContext = null;

function switchPeopleSubView(viewName) {
  activePeopleView = viewName;
  document.querySelectorAll("[data-people-view]").forEach((b) => {
    b.classList.toggle("active", b.dataset.peopleView === viewName);
  });
  $("people-view-persons").classList.toggle("hidden", viewName !== "persons");
  $("people-view-clusters").classList.toggle("hidden", viewName !== "clusters");
  $("people-view-suggestions").classList.toggle("hidden", viewName !== "suggestions");

  if (viewName === "clusters") loadClusters();
  else if (viewName === "suggestions") loadSuggestions();
}

document.querySelectorAll("[data-people-view]").forEach((btn) => {
  btn.addEventListener("click", () => switchPeopleSubView(btn.dataset.peopleView));
});

async function loadPeopleTab(autoOpenAssistant = false) {
  try {
    const [statusData, personsData] = await Promise.all([
      api("/api/faces/status"),
      api("/api/persons"),
    ]);
    const eng = statusData.engine || {};
    const st = statusData.stats || {};
    personsCache = personsData.persons || [];

    const badge = $("face-engine-badge");
    if (eng.available) {
      badge.className = "badge badge-good";
      badge.textContent = `ONNX aktiv · ${eng.provider || "CPU"}`;
    } else {
      badge.className = "badge badge-warn";
      badge.textContent = `Modelle fehlen (${(eng.missing || []).join(", ")})`;
    }

    $("people-summary").textContent =
      `${st.scanned_wichtig || 0} von ${st.total_wichtig || 0} „Wichtig“-Bildern gescannt · ` +
      `${st.total_faces || 0} Gesichter erkannt · ${st.assigned_faces || 0} zugeordnet · ` +
      `${st.cluster_count || 0} offene Cluster · ${st.suggested_faces || 0} Vorschläge`;

    $("cnt-persons").textContent = personsCache.length;
    $("cnt-clusters").textContent = st.cluster_count || 0;
    $("cnt-suggestions").textContent = st.suggested_faces || 0;

    renderPersonsGrid();
    if (selectedPersonIds.size > 0) {
      await loadPersonPhotos(true);
    }

    if (autoOpenAssistant) {
      if ((st.cluster_count || 0) > 0) {
        switchPeopleSubView("clusters");
        showToast(`${st.cluster_count} neue Gesichter-Cluster bereit zur Zuordnung!`);
      } else if ((st.suggested_faces || 0) > 0) {
        switchPeopleSubView("suggestions");
        showToast(`${st.suggested_faces} unklare Vorschläge bereit zur Prüfung.`);
      }
    } else if (activePeopleView === "clusters") {
      await loadClusters();
    } else if (activePeopleView === "suggestions") {
      await loadSuggestions();
    }
  } catch (err) {
    showToast(err.message, true);
  }
}

function renderPersonsGrid() {
  const grid = $("persons-grid");
  if (!personsCache.length) {
    grid.innerHTML =
      '<div class="empty-state card">Noch keine Personen benannt. Starte oben den Gesichter-Scan für deine „Wichtig“-Bilder und ordne anschließend unter <strong>Neue Cluster zuordnen</strong> deine Hauptpersonen zu.</div>';
    $("person-photos-section").classList.add("hidden");
    return;
  }
  grid.innerHTML = "";
  personsCache.forEach((p) => {
    const card = document.createElement("div");
    card.className = `person-card ${selectedPersonIds.has(p.id) ? "selected" : ""}`;
    card.addEventListener("click", async () => {
      if (selectedPersonIds.has(p.id)) selectedPersonIds.delete(p.id);
      else selectedPersonIds.add(p.id);
      renderPersonsGrid();
      await loadPersonPhotos(true);
      if (selectedPersonIds.size > 0) {
        $("person-photos-section").scrollIntoView({ behavior: "smooth", block: "start" });
      }
    });

    const editBtn = document.createElement("button");
    editBtn.type = "button";
    editBtn.className = "person-edit-btn";
    editBtn.title = "Namen bearbeiten / umbenennen";
    editBtn.textContent = "✎";
    editBtn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      renamePersonById(p.id);
    });

    const avatar = document.createElement("img");
    avatar.className = "person-avatar";
    avatar.loading = "lazy";
    if (p.cover_crop) avatar.src = `/api/faces/crops/${encodeURIComponent(p.cover_crop)}`;
    avatar.alt = p.name;

    const name = document.createElement("div");
    name.className = "person-name";
    name.textContent = p.name;
    name.title = p.name;

    const cnt = document.createElement("div");
    cnt.className = "small muted";
    cnt.textContent = `${p.photo_count || 0} Fotos`;

    const badges = document.createElement("div");
    badges.className = "person-age-badges";
    (p.age_sets || []).forEach((s) => {
      const b = document.createElement("span");
      b.className = "mini-tag age-badge-editable";
      const yrText = s.year_from && s.year_to ? ` ${s.year_from}–${s.year_to}` : "";
      b.textContent = `${AGE_GROUP_LABELS[s.age_group] || s.age_group}${yrText} ✎`;
      b.title = "Klicken, um diese Altersstufe zu ändern";
      b.addEventListener("click", (ev) => {
        ev.stopPropagation();
        openAgeSetModal(p, s);
      });
      badges.appendChild(b);
    });

    card.append(editBtn, avatar, name, cnt, badges);
    grid.appendChild(card);
  });
}

function buildPersonPhotoCard(item) {
  const card = document.createElement("div");
  card.className = `photo-card ${inspectedPersonPhoto && inspectedPersonPhoto.id === item.id ? "selected" : ""}`;
  card.addEventListener("click", () => openPersonPhotoInspector(item));

  const img = document.createElement("img");
  img.loading = "lazy";
  if (item.thumbnail_name) img.src = `/api/thumbnails/${encodeURIComponent(item.thumbnail_name)}`;
  img.alt = item.file_name;

  const body = document.createElement("div");
  body.className = "photo-card-body";
  const title = document.createElement("div");
  title.className = "photo-card-title";
  title.textContent = item.file_name;
  title.title = item.file_name;
  const dt = document.createElement("div");
  dt.className = "small muted";
  dt.textContent = (item.exif_date || item.mtime_iso || "").slice(0, 10);
  body.append(title, dt);
  card.append(img, body);
  return card;
}

function updatePersonPhotosSummary() {
  const ids = Array.from(selectedPersonIds);
  const names = ids
    .map((id) => personsCache.find((p) => p.id === id)?.name)
    .filter(Boolean);
  const loadedNote = personPhotosTotal > personPhotosItems.length ? ` (${personPhotosItems.length} geladen)` : "";
  const label = ids.length > 1 ? "gemeinsame Fotos" : "Fotos";
  $("person-photos-title").textContent = `${names.join(" + ")} — ${personPhotosTotal} ${label}${loadedNote}`;

  const sentinel = $("person-photos-sentinel");
  if (personPhotosItems.length < personPhotosTotal) {
    sentinel.textContent = personPhotosLoading ? "Lade weitere Fotos…" : "Nach unten scrollen für weitere Fotos…";
    sentinel.classList.remove("hidden");
  } else if (personPhotosTotal > PERSON_PHOTOS_PAGE_SIZE) {
    sentinel.textContent = `Alle ${personPhotosTotal} Fotos angezeigt.`;
    sentinel.classList.remove("hidden");
  } else {
    sentinel.classList.add("hidden");
  }
}

async function loadPersonPhotos(reset = true) {
  const sec = $("person-photos-section");
  if (selectedPersonIds.size === 0) {
    sec.classList.add("hidden");
    personPhotosItems = [];
    personPhotosTotal = 0;
    return;
  }
  if (personPhotosLoading) return;
  if (!reset && personPhotosItems.length >= personPhotosTotal) return;

  sec.classList.remove("hidden");
  const ids = Array.from(selectedPersonIds);
  const singleSelected = ids.length === 1;
  $("btn-person-rename").classList.toggle("hidden", !singleSelected);
  $("btn-person-delete").classList.toggle("hidden", !singleSelected);
  $("person-filter-age").disabled = !singleSelected;

  personPhotosLoading = true;
  if (reset) {
    personPhotosItems = [];
    personPhotosTotal = 0;
  }
  const offset = reset ? 0 : personPhotosItems.length;
  const params = new URLSearchParams({
    person_ids: ids.join(","),
    age_group: singleSelected ? $("person-filter-age").value : "",
    year: $("person-filter-year").value.trim(),
    sort: $("person-filter-sort").value || "date_desc",
    limit: String(PERSON_PHOTOS_PAGE_SIZE),
    offset: String(offset),
  });

  if (!reset) {
    $("person-photos-sentinel").textContent = "Lade weitere Fotos…";
    $("person-photos-sentinel").classList.remove("hidden");
  }

  try {
    const data = await api(`/api/persons/photos?${params.toString()}`);
    const batch = data.items || [];
    personPhotosTotal = data.total ?? 0;
    const grid = $("person-photos-grid");
    if (reset) {
      personPhotosItems = batch;
      grid.innerHTML = "";
      if (!batch.length) {
        grid.innerHTML = '<div class="empty-state card">Keine Fotos für diese Auswahl/Filter gefunden.</div>';
      } else {
        batch.forEach((item) => grid.appendChild(buildPersonPhotoCard(item)));
      }
    } else {
      personPhotosItems = personPhotosItems.concat(batch);
      batch.forEach((item) => grid.appendChild(buildPersonPhotoCard(item)));
    }
    updatePersonPhotosSummary();
  } catch (err) {
    showToast(err.message, true);
  } finally {
    personPhotosLoading = false;
    if (selectedPersonIds.size > 0) updatePersonPhotosSummary();
  }
}

const personPhotosObserver = new IntersectionObserver(
  (entries) => {
    if (
      entries.some((e) => e.isIntersecting) &&
      selectedPersonIds.size > 0 &&
      personPhotosItems.length < personPhotosTotal
    ) {
      loadPersonPhotos(false);
    }
  },
  { rootMargin: "250px" }
);
personPhotosObserver.observe($("person-photos-sentinel"));

async function openPersonPhotoInspector(item) {
  inspectedPersonPhoto = item;
  $("person-photos-layout").classList.add("with-inspector");
  $("person-photo-inspector").classList.remove("hidden");
  $("pinsp-filename").textContent = item.file_name;
  $("pinsp-img").src = `/api/images/${item.id}/preview`;
  $("pinsp-date").textContent = (item.exif_date || item.mtime_iso || "").slice(0, 16);
  $("pinsp-path").textContent = item.target_path || item.source_path || "";

  const boxesLayer = $("pinsp-face-boxes");
  const facesList = $("pinsp-faces-list");
  boxesLayer.innerHTML = "";
  facesList.innerHTML = "";
  try {
    const data = await api(`/api/images/${item.id}/faces`);
    (data.faces || []).forEach((f) => {
      const marker = document.createElement("div");
      marker.className = "face-box-marker";
      marker.style.left = `${(f.bbox_x || 0) * 100}%`;
      marker.style.top = `${(f.bbox_y || 0) * 100}%`;
      marker.style.width = `${(f.bbox_w || 0) * 100}%`;
      marker.style.height = `${(f.bbox_h || 0) * 100}%`;
      const lbl = document.createElement("span");
      lbl.className = "face-box-label";
      lbl.textContent = f.person_name || "Unbekannt";
      marker.appendChild(lbl);
      boxesLayer.appendChild(marker);

      const chip = document.createElement("span");
      chip.className = "pinsp-face-chip";
      const ageTxt = f.age_group && f.age_group !== "allgemein" ? ` (${AGE_GROUP_LABELS[f.age_group] || f.age_group})` : "";
      const txt = document.createElement("span");
      txt.textContent = `${f.person_name || "Unbekannt"}${ageTxt}`;
      chip.appendChild(txt);

      if (f.person_id) {
        const rmBtn = document.createElement("button");
        rmBtn.type = "button";
        rmBtn.title = "Falsche Zuordnung von diesem Foto entfernen";
        rmBtn.textContent = "✕";
        rmBtn.addEventListener("click", async () => {
          try {
            await api(`/api/faces/${f.id}/decide`, {
              method: "POST",
              body: JSON.stringify({ action: "reject", recluster: false }),
            });
            showToast(`Zuordnung „${f.person_name}“ von diesem Foto entfernt.`);
            await loadPeopleTab();
            await openPersonPhotoInspector(item);
          } catch (err) {
            showToast(err.message, true);
          }
        });
        chip.appendChild(rmBtn);
      }
      facesList.appendChild(chip);
    });
  } catch {}
}

$("btn-pinsp-close").addEventListener("click", () => {
  inspectedPersonPhoto = null;
  $("person-photos-layout").classList.remove("with-inspector");
  $("person-photo-inspector").classList.add("hidden");
});

$("btn-pinsp-reveal").addEventListener("click", async () => {
  if (!inspectedPersonPhoto) return;
  try {
    await api(`/api/images/${inspectedPersonPhoto.id}/reveal`, { method: "POST" });
  } catch (err) {
    showToast(err.message, true);
  }
});

$("person-filter-age").addEventListener("change", () => loadPersonPhotos(true));
$("person-filter-sort").addEventListener("change", () => loadPersonPhotos(true));
$("person-filter-year").addEventListener("input", () => {
  clearTimeout($("person-filter-year")._t);
  $("person-filter-year")._t = setTimeout(() => loadPersonPhotos(true), 250);
});
$("btn-person-clear-sel").addEventListener("click", () => {
  selectedPersonIds.clear();
  renderPersonsGrid();
  $("person-photos-section").classList.add("hidden");
});

async function renamePersonById(personId) {
  const p = personsCache.find((x) => x.id === personId);
  const nextName = prompt(
    "Neuer Name für diese Person (bei bereits bestehendem Namen werden beide zusammengeführt):",
    p?.name || ""
  );
  if (!nextName || !nextName.trim() || nextName.trim() === (p?.name || "")) return;
  try {
    const res = await api(`/api/persons/${personId}`, {
      method: "PATCH",
      body: JSON.stringify({ name: nextName.trim() }),
    });
    if (res.person && res.person.id !== personId && selectedPersonIds.has(personId)) {
      selectedPersonIds.delete(personId);
      selectedPersonIds.add(res.person.id);
    }
    showToast(`Name geändert in „${nextName.trim()}“.`);
    await loadPeopleTab();
  } catch (err) {
    showToast(err.message, true);
  }
}

$("btn-person-rename").addEventListener("click", async () => {
  const ids = Array.from(selectedPersonIds);
  if (ids.length !== 1) return;
  await renamePersonById(ids[0]);
});

$("btn-person-delete").addEventListener("click", async () => {
  const ids = Array.from(selectedPersonIds);
  if (ids.length !== 1) return;
  const p = personsCache.find((x) => x.id === ids[0]);
  if (!confirm(`Person „${p?.name || ""}“ entfernen? Fotos bleiben unverändert, die Gesichter werden wieder unzugeordnet.`)) return;
  try {
    await api(`/api/persons/${ids[0]}`, { method: "DELETE" });
    selectedPersonIds.clear();
    showToast("Person entfernt.");
    await loadPeopleTab();
  } catch (err) {
    showToast(err.message, true);
  }
});

// Mini-Modal zum Ändern einer Altersstufe
let editingAgeSet = null;

function openAgeSetModal(person, ageSet) {
  editingAgeSet = { person, ageSet };
  $("agemodal-title").textContent = `Altersstufe ändern — ${person.name}`;
  const yrText = ageSet.year_from && ageSet.year_to ? ` (${ageSet.year_from}–${ageSet.year_to})` : "";
  $("agemodal-sub").textContent =
    `Aktuell: ${AGE_GROUP_LABELS[ageSet.age_group] || ageSet.age_group}${yrText} · ` +
    `${ageSet.face_count || ageSet.sample_count || 0} Gesichter. Falls die neue Altersstufe bereits existiert, werden beide Sets zusammengeführt.`;
  $("agemodal-select").value = ageSet.age_group || "allgemein";
  $("age-set-modal").classList.remove("hidden");
}

function closeAgeSetModal() {
  editingAgeSet = null;
  $("age-set-modal").classList.add("hidden");
}

$("btn-agemodal-close").addEventListener("click", closeAgeSetModal);
$("btn-agemodal-cancel").addEventListener("click", closeAgeSetModal);
$("age-set-modal").addEventListener("click", (e) => {
  if (e.target === $("age-set-modal")) closeAgeSetModal();
});
$("btn-agemodal-save").addEventListener("click", async () => {
  if (!editingAgeSet) return;
  const newGroup = $("agemodal-select").value;
  const sid = editingAgeSet.ageSet.id;
  try {
    await api(`/api/persons/age-sets/${sid}`, {
      method: "PATCH",
      body: JSON.stringify({ age_group: newGroup, recluster: true }),
    });
    closeAgeSetModal();
    showToast(`Altersstufe geändert in „${AGE_GROUP_LABELS[newGroup] || newGroup}“.`);
    await loadPeopleTab();
  } catch (err) {
    showToast(err.message, true);
  }
});

// Kontext-Vorschau-Modal für Cluster-Samples (inkl. Einzel-Zuordnung als Trainings-Vorbild)
function openFacePreviewModal(sample, onRemoved, onAssignedSingle) {
  modalFaceContext = { sample, onRemoved, onAssignedSingle };
  $("fmodal-title").textContent = sample.file_name || "Vorschau";
  $("fmodal-img").src = `/api/images/${sample.image_id}/preview`;
  $("fmodal-meta").textContent = `Aufnahme: ${(sample.exif_date || sample.mtime_iso || "–").slice(0, 16)}`;
  $("btn-fmodal-remove").classList.toggle("hidden", !onRemoved);

  const assignRow = $("fmodal-assign-row");
  if (assignRow && onAssignedSingle) {
    assignRow.classList.remove("hidden");
    const sel = $("fmodal-person-sel");
    sel.innerHTML = '<option value="">Neue Person anlegen…</option>';
    personsCache.forEach((p) => {
      const opt = document.createElement("option");
      opt.value = String(p.id);
      opt.textContent = `Bestehend: ${p.name}`;
      sel.appendChild(opt);
    });
    $("fmodal-person-name").value = "";
    $("fmodal-person-name").disabled = false;
  } else if (assignRow) {
    assignRow.classList.add("hidden");
  }
  $("face-preview-modal").classList.remove("hidden");
}

function closeFacePreviewModal() {
  modalFaceContext = null;
  $("face-preview-modal").classList.add("hidden");
  $("fmodal-img").src = "";
}

$("btn-fmodal-close").addEventListener("click", closeFacePreviewModal);
$("face-preview-modal").addEventListener("click", (e) => {
  if (e.target === $("face-preview-modal")) closeFacePreviewModal();
});
$("fmodal-person-sel").addEventListener("change", () => {
  const hasExisting = Boolean($("fmodal-person-sel").value);
  $("fmodal-person-name").disabled = hasExisting;
  if (hasExisting) $("fmodal-person-name").value = "";
});
$("btn-fmodal-remove").addEventListener("click", async () => {
  if (!modalFaceContext?.onRemoved) return;
  const fn = modalFaceContext.onRemoved;
  closeFacePreviewModal();
  await fn();
});
$("btn-fmodal-assign").addEventListener("click", async () => {
  if (!modalFaceContext?.sample) return;
  const pid = $("fmodal-person-sel").value ? Number($("fmodal-person-sel").value) : null;
  const pname = $("fmodal-person-name").value.trim();
  const ageGroup = $("fmodal-age-sel").value || "allgemein";
  if (!pid && !pname) {
    showToast("Bitte eine bestehende Person wählen oder einen neuen Namen eingeben.", true);
    return;
  }
  const sample = modalFaceContext.sample;
  const onAssigned = modalFaceContext.onAssignedSingle;
  try {
    await api(`/api/faces/${sample.id}/decide`, {
      method: "POST",
      body: JSON.stringify({
        action: "assign",
        person_id: pid,
        person_name: pname,
        age_group: ageGroup,
        recluster: false,
      }),
    });
    closeFacePreviewModal();
    showToast("Gesicht als Vorbild zugeordnet. Nach 3–5 Vorbildern pro Person oben „Zuordnung aktualisieren“ klicken.");
    if (onAssigned) await onAssigned();
  } catch (err) {
    showToast(err.message, true);
  }
});

async function loadClusters() {
  try {
    const includeRare = $("chk-include-rare-clusters").checked;
    const data = await api(`/api/faces/clusters?include_rare=${includeRare ? "true" : "false"}`);
    clustersCache = data.clusters || [];
    renderClusters();
  } catch (err) {
    showToast(err.message, true);
  }
}

function renderClusters() {
  const list = $("clusters-list");
  if (!clustersCache.length) {
    list.innerHTML =
      '<div class="empty-state card">Aktuell keine unbenannten häufigen Gesichter-Cluster vorhanden.</div>';
    return;
  }
  list.innerHTML = "";
  clustersCache.forEach((cl) => {
    const card = document.createElement("div");
    card.className = "cluster-card";

    let remainingFaces = cl.face_count;
    let loadedSamples = [...(cl.samples || [])];

    const hdr = document.createElement("div");
    hdr.className = "cluster-header";
    const hdrTitle = document.createElement("strong");
    const updateHdr = () => {
      const yrSpan = cl.year_min && cl.year_max
        ? (cl.year_min === cl.year_max ? ` · Jahr ${cl.year_min}` : ` · Zeitraum ${cl.year_min}–${cl.year_max}`)
        : "";
      hdrTitle.textContent = `Cluster #${cl.cluster_id} — ${remainingFaces} Gesichter${yrSpan}`;
    };
    updateHdr();
    hdr.appendChild(hdrTitle);

    const samplesDiv = document.createElement("div");
    samplesDiv.className = "cluster-samples";

    const loadMoreBtn = document.createElement("button");
    loadMoreBtn.type = "button";
    loadMoreBtn.className = "btn btn-secondary small-chip";

    const updateLoadMoreBtn = () => {
      const left = Math.max(0, remainingFaces - loadedSamples.length);
      if (left > 0) {
        loadMoreBtn.textContent = `+ Weitere Beispiele laden (${left} weitere)`;
        loadMoreBtn.classList.remove("hidden");
      } else {
        loadMoreBtn.classList.add("hidden");
      }
    };

    const removeSampleFromCluster = async (sample, wrapEl) => {
      try {
        await api(`/api/faces/${sample.id}/decide`, {
          method: "POST",
          body: JSON.stringify({ action: "remove_from_cluster", recluster: false }),
        });
        wrapEl.remove();
        loadedSamples = loadedSamples.filter((x) => x.id !== sample.id);
        remainingFaces = Math.max(0, remainingFaces - 1);
        updateHdr();
        updateLoadMoreBtn();
        showToast("Falsches Bild aus Cluster entfernt.");
        if (remainingFaces === 0) {
          card.remove();
        }
      } catch (err) {
        showToast(err.message, true);
      }
    };

    const appendSampleEl = (s) => {
      if (!s.crop_name) return;
      const wrap = document.createElement("div");
      wrap.className = "cluster-sample-item";

      const img = document.createElement("img");
      img.loading = "lazy";
      img.src = `/api/faces/crops/${encodeURIComponent(s.crop_name)}`;
      img.title = `${s.file_name} (${(s.exif_date || s.mtime_iso || "").slice(0, 10)}) — Klick für Vollbild`;
      img.addEventListener("click", () =>
        openFacePreviewModal(
          s,
          () => removeSampleFromCluster(s, wrap),
          async () => {
            wrap.remove();
            loadedSamples = loadedSamples.filter((x) => x.id !== s.id);
            remainingFaces = Math.max(0, remainingFaces - 1);
            updateHdr();
            updateLoadMoreBtn();
            const pData = await api("/api/persons");
            personsCache = pData.persons || [];
            $("cnt-persons").textContent = personsCache.length;
          }
        )
      );

      const rmBtn = document.createElement("button");
      rmBtn.type = "button";
      rmBtn.className = "sample-remove-btn";
      rmBtn.title = "Falsches Gesicht aus diesem Cluster entfernen";
      rmBtn.textContent = "✕";
      rmBtn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        removeSampleFromCluster(s, wrap);
      });

      wrap.append(img, rmBtn);
      samplesDiv.insertBefore(wrap, loadMoreBtn);
    };

    samplesDiv.appendChild(loadMoreBtn);
    loadedSamples.forEach(appendSampleEl);
    updateLoadMoreBtn();

    loadMoreBtn.addEventListener("click", async () => {
      loadMoreBtn.disabled = true;
      try {
        const res = await api(
          `/api/faces/clusters/${cl.cluster_id}/samples?offset=${loadedSamples.length}&limit=12`
        );
        const existingIds = new Set(loadedSamples.map((x) => x.id));
        const fresh = (res.items || []).filter((x) => !existingIds.has(x.id));
        remainingFaces = res.total ?? remainingFaces;
        fresh.forEach((s) => {
          loadedSamples.push(s);
          appendSampleEl(s);
        });
        updateHdr();
        updateLoadMoreBtn();
      } catch (err) {
        showToast(err.message, true);
      } finally {
        loadMoreBtn.disabled = false;
      }
    });

    const row = document.createElement("div");
    row.className = "cluster-assign-row";

    const existingSel = document.createElement("select");
    existingSel.innerHTML = '<option value="">Neue Person anlegen…</option>';
    personsCache.forEach((p) => {
      const opt = document.createElement("option");
      opt.value = String(p.id);
      opt.textContent = `Bestehend: ${p.name}`;
      existingSel.appendChild(opt);
    });

    const nameInput = document.createElement("input");
    nameInput.type = "text";
    nameInput.placeholder = "Neuer Personenname (z. B. Max)";
    existingSel.addEventListener("change", () => {
      nameInput.disabled = Boolean(existingSel.value);
      if (existingSel.value) nameInput.value = "";
    });

    const ageSel = document.createElement("select");
    Object.entries(AGE_GROUP_LABELS).forEach(([k, v]) => {
      const opt = document.createElement("option");
      opt.value = k;
      opt.textContent = `Altersstufe: ${v}`;
      ageSel.appendChild(opt);
    });

    const btnAssign = document.createElement("button");
    btnAssign.type = "button";
    btnAssign.className = "btn btn-good";
    btnAssign.textContent = "Zuordnen & nachlernen";
    btnAssign.addEventListener("click", async () => {
      const personId = existingSel.value ? Number(existingSel.value) : null;
      const personName = nameInput.value.trim();
      if (!personId && !personName) {
        showToast("Bitte eine bestehende Person wählen oder einen neuen Namen eingeben.", true);
        return;
      }
      try {
        const res = await api(`/api/faces/clusters/${cl.cluster_id}/assign`, {
          method: "POST",
          body: JSON.stringify({
            person_id: personId,
            person_name: personName,
            age_group: ageSel.value,
            year_from: cl.year_min,
            year_to: cl.year_max,
            recluster: true,
          }),
        });
        const autoExtra = res.recluster?.auto_assigned ? ` · ${res.recluster.auto_assigned} weitere automatisch erkannt` : "";
        showToast(`${res.assigned} Gesichter zugeordnet${autoExtra}.`);
        await loadPeopleTab();
      } catch (err) {
        showToast(err.message, true);
      }
    });

    const btnSplit = document.createElement("button");
    btnSplit.type = "button";
    btnSplit.className = "btn btn-accent";
    btnSplit.title = "Teilt diesen Cluster per Kosinus-Clustering gezielt in 2 neue Teil-Cluster auf (z. B. bei sehr ähnlichen Geschwistern)";
    btnSplit.textContent = "In 2 aufteilen";
    btnSplit.classList.toggle("hidden", remainingFaces < 4);
    btnSplit.addEventListener("click", async () => {
      try {
        const res = await api(`/api/faces/clusters/${cl.cluster_id}/split`, {
          method: "POST",
          body: JSON.stringify({ parts: 2 }),
        });
        const partsInfo = (res.split?.new_clusters || [])
          .map((x) => `#${x.cluster_id} (${x.face_count})`)
          .join(" & ");
        showToast(`Cluster aufgeteilt in: ${partsInfo}`);
        await loadPeopleTab();
      } catch (err) {
        showToast(err.message, true);
      }
    });

    const btnIgnore = document.createElement("button");
    btnIgnore.type = "button";
    btnIgnore.className = "btn btn-secondary";
    btnIgnore.textContent = "Ignorieren";
    btnIgnore.addEventListener("click", async () => {
      try {
        await api(`/api/faces/clusters/${cl.cluster_id}/ignore`, { method: "POST" });
        showToast("Cluster ignoriert.");
        await loadPeopleTab();
      } catch (err) {
        showToast(err.message, true);
      }
    });

    row.append(existingSel, nameInput, ageSel, btnAssign, btnSplit, btnIgnore);
    card.append(hdr, samplesDiv, row);
    list.appendChild(card);
  });
}

$("chk-include-rare-clusters").addEventListener("change", loadClusters);

async function loadSuggestions() {
  try {
    const data = await api("/api/faces/suggestions?limit=80");
    suggestionsCache = data.items || [];
    if (suggestionIndex >= suggestionsCache.length) suggestionIndex = 0;
    renderSuggestion();
  } catch (err) {
    showToast(err.message, true);
  }
}

function renderSuggestion() {
  const box = $("suggestions-container");
  if (!suggestionsCache.length) {
    box.innerHTML = '<div class="empty-state">Alle unklaren Vorschläge sind geklärt.</div>';
    return;
  }
  const item = suggestionsCache[suggestionIndex];
  const confPct = Math.round((item.match_confidence || 0) * 100);
  const ageTxt = item.age_group && item.age_group !== "allgemein" ? ` · ${AGE_GROUP_LABELS[item.age_group] || item.age_group}` : "";

  box.innerHTML = "";
  const wrap = document.createElement("div");
  wrap.className = "suggestion-card";

  const left = document.createElement("div");
  left.style.textAlign = "center";
  const cropImg = document.createElement("img");
  cropImg.className = "suggestion-crop";
  if (item.crop_name) cropImg.src = `/api/faces/crops/${encodeURIComponent(item.crop_name)}`;
  cropImg.alt = item.person_name || "Gesicht";
  const counter = document.createElement("div");
  counter.className = "small muted";
  counter.style.marginTop = "6px";
  counter.textContent = `Vorschlag ${suggestionIndex + 1} von ${suggestionsCache.length}`;
  left.append(cropImg, counter);

  const right = document.createElement("div");
  const title = document.createElement("h3");
  title.style.margin = "0 0 6px";
  title.textContent = `Ist das „${item.person_name || "Unbekannt"}“${ageTxt}? (${confPct} % Ähnlichkeit)`;

  const meta = document.createElement("p");
  meta.className = "small muted";
  meta.style.margin = "0 0 12px";
  meta.textContent = `${item.file_name} · ${(item.exif_date || item.mtime_iso || "").slice(0, 10)} · Tastatur: J = Ja · N = Nein · I = Ignorieren · S = Überspringen`;

  const actions = document.createElement("div");
  actions.className = "detail-actions";

  const btnYes = document.createElement("button");
  btnYes.className = "btn btn-good";
  btnYes.textContent = `J · Ja, ist ${item.person_name || "korrekt"}`;
  btnYes.addEventListener("click", () => decideSuggestion("confirm"));

  const btnNo = document.createElement("button");
  btnNo.className = "btn btn-warn";
  btnNo.textContent = "N · Nein (falsch)";
  btnNo.addEventListener("click", () => decideSuggestion("reject"));

  const btnIgn = document.createElement("button");
  btnIgn.className = "btn btn-secondary";
  btnIgn.textContent = "I · Person ignorieren";
  btnIgn.addEventListener("click", () => decideSuggestion("ignore"));

  const btnSkip = document.createElement("button");
  btnSkip.className = "btn btn-secondary";
  btnSkip.textContent = "S · Überspringen";
  btnSkip.addEventListener("click", () => {
    suggestionIndex = (suggestionIndex + 1) % suggestionsCache.length;
    renderSuggestion();
  });

  actions.append(btnYes, btnNo, btnIgn, btnSkip);

  // Alternative Person direkt zuordnen
  const altRow = document.createElement("div");
  altRow.className = "cluster-assign-row";
  altRow.style.marginBottom = "10px";
  const altSel = document.createElement("select");
  altSel.innerHTML = '<option value="">Andere Person zuordnen…</option>';
  personsCache.forEach((p) => {
    const opt = document.createElement("option");
    opt.value = String(p.id);
    opt.textContent = p.name;
    altSel.appendChild(opt);
  });
  const altAge = document.createElement("select");
  Object.entries(AGE_GROUP_LABELS).forEach(([k, v]) => {
    const opt = document.createElement("option");
    opt.value = k;
    opt.textContent = v;
    altAge.appendChild(opt);
  });
  const btnAlt = document.createElement("button");
  btnAlt.className = "btn btn-primary";
  btnAlt.textContent = "Zuweisen";
  btnAlt.addEventListener("click", () => {
    if (!altSel.value) {
      showToast("Bitte zuerst eine Person auswählen.", true);
      return;
    }
    decideSuggestion("assign", Number(altSel.value), altAge.value);
  });
  altRow.append(altSel, altAge, btnAlt);

  const ctxImg = document.createElement("img");
  ctxImg.className = "suggestion-context-img";
  ctxImg.src = `/api/images/${item.image_id}/preview`;
  ctxImg.alt = item.file_name;

  right.append(title, meta, actions, altRow, ctxImg);
  wrap.append(left, right);
  box.appendChild(wrap);
}

async function decideSuggestion(action, personId = null, ageGroup = "allgemein") {
  if (!suggestionsCache.length) return;
  const item = suggestionsCache[suggestionIndex];
  try {
    await api(`/api/faces/${item.id}/decide`, {
      method: "POST",
      body: JSON.stringify({
        action,
        person_id: personId,
        age_group: ageGroup,
        recluster: false,
      }),
    });
    suggestionsCache.splice(suggestionIndex, 1);
    if (suggestionIndex >= suggestionsCache.length) suggestionIndex = 0;
    $("cnt-suggestions").textContent = suggestionsCache.length;
    renderSuggestion();
    if (!suggestionsCache.length) {
      await api("/api/faces/cluster", { method: "POST" });
      await loadPeopleTab();
    }
  } catch (err) {
    showToast(err.message, true);
  }
}

document.addEventListener("keydown", (e) => {
  if (!$("tab-people").classList.contains("active") || activePeopleView !== "suggestions") return;
  if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName)) return;
  if (!suggestionsCache.length) return;
  const k = e.key.toLowerCase();
  if (k === "j") decideSuggestion("confirm");
  else if (k === "n") decideSuggestion("reject");
  else if (k === "i") decideSuggestion("ignore");
  else if (k === "s") {
    suggestionIndex = (suggestionIndex + 1) % suggestionsCache.length;
    renderSuggestion();
  }
});

$("btn-face-scan").addEventListener("click", async () => {
  try {
    await api("/api/faces/scan", {
      method: "POST",
      body: JSON.stringify({ category_filter: "wichtig", rescan_all: false }),
    });
    showToast("Gesichter-Scan für „Wichtig“-Bilder gestartet.");
  } catch (err) {
    showToast(err.message, true);
  }
});

$("btn-face-cluster").addEventListener("click", async () => {
  try {
    const res = await api("/api/faces/cluster", { method: "POST" });
    const r = res.result || {};
    showToast(
      `Aktualisiert: ${r.auto_assigned || 0} automatisch zugeordnet, ${r.clusters || 0} Cluster, ${r.suggested || 0} Vorschläge.`
    );
    await loadPeopleTab();
  } catch (err) {
    showToast(err.message, true);
  }
});

$("btn-face-cancel").addEventListener("click", async () => {
  await api("/api/run/cancel", { method: "POST" });
  showToast("Gesichter-Scan wird abgebrochen…");
});

$("btn-face-reset").addEventListener("click", async () => {
  if (!confirm("Nur Gesichter- & Personendaten zurücksetzen? Bilder, Schlagworte und Geodaten bleiben unberührt.")) {
    return;
  }
  try {
    await api("/api/faces/reset", { method: "POST" });
    selectedPersonIds.clear();
    showToast("Gesichterdaten zurückgesetzt.");
    await loadPeopleTab();
  } catch (err) {
    showToast(err.message, true);
  }
});

// Init
loadConfig();
connectSSE();
