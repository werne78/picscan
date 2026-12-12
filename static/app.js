// PicScan Web-UI (100% lokal, keine externen Abhängigkeiten)

const $ = (id) => document.getElementById(id);

let currentConfig = null;
let lastWorkerState = "idle";
let reviewItems = [];
let selectedIndex = -1;
let activeFilter = "review";
let eventSource = null;
let searchItems = [];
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
  if (cat === "review" || cat === "unklar") return "badge-warn";
  return "badge-err";
}

function catLabel(cat) {
  if (cat === "wichtig") return "Wichtig";
  if (cat === "unwichtig") return "Unwichtig";
  if (cat === "review" || cat === "unklar") return "Review";
  return cat || "Offen";
}

// --- Tabs ---
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    $(`tab-${btn.dataset.tab}`).classList.add("active");
    if (btn.dataset.tab === "review") {
      loadReviewList();
    } else if (btn.dataset.tab === "search") {
      loadSearchFacets();
      runSearch();
    }
  });
});

// --- Dashboard & SSE ---
function renderStatus(snap) {
  const stats = snap.stats || {};
  $("stat-total").textContent = stats.total ?? 0;
  $("stat-wichtig").textContent = stats.wichtig ?? 0;
  $("stat-unwichtig").textContent = stats.unwichtig ?? 0;
  $("stat-review").textContent = stats.review ?? 0;
  $("stat-copied").textContent = stats.copied ?? 0;
  $("stat-duplicates").textContent = stats.duplicates ?? 0;
  $("stat-errors").textContent = stats.errors ?? 0;
  $("badge-review").textContent = stats.review ?? 0;

  const stateLabels = {
    idle: "Bereit",
    scanning: "Scanne Ordner…",
    analyzing: "KI analysiert Bilder…",
    copying: "Kopiere Dateien…",
    paused: "Pausiert",
    completed: "Abgeschlossen",
    cancelled: "Abgebrochen",
    error: "Fehler aufgetreten",
  };
  $("worker-state-title").textContent = stateLabels[snap.state] || snap.state;
  $("worker-phase").textContent = snap.phase_message || "";

  const total = stats.total || 0;
  const done = total - (stats.pending || 0);
  const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0;
  $("progress-fill").style.width = `${pct}%`;
  $("progress-percent").textContent = `${pct} % (${done}/${total})`;
  $("progress-speed").textContent = `${snap.images_per_min || 0} Bilder/Min.`;
  $("progress-eta").textContent = formatEta(snap.eta_seconds);

  lastWorkerState = snap.state || "idle";
  const running = ["scanning", "analyzing", "copying"].includes(snap.state);
  const paused = snap.state === "paused";
  const hasPending = (stats.pending || 0) > 0;

  $("btn-start").classList.toggle("hidden", running || paused || (!running && !paused && hasPending));
  $("btn-rescan").disabled = running || paused;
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

$("btn-rescan").addEventListener("click", async () => {
  try {
    const res = await api("/api/run/rescan", {
      method: "POST",
      body: JSON.stringify({ force_reanalyze: false }),
    });
    renderStatus(res.status);
    showToast(
      `Input-Ordner eingelesen: ${res.result.found} Bilder (${res.result.new} neu, ${res.result.removed} entfernt).`
    );
  } catch (err) {
    showToast(err.message, true);
  }
});

$("btn-catalog-output").addEventListener("click", async () => {
  try {
    await api("/api/run/catalog-output", { method: "POST" });
    showToast("Nachträgliche Katalogisierung des Output-Ordners gestartet.");
  } catch (err) {
    showToast(err.message, true);
  }
});

$("btn-rescan-force").addEventListener("click", async () => {
  if (!confirm("Input-Ordner neu einlesen und alle Bilder für eine vollständige Neuanalyse vormerken? Originale bleiben unberührt.")) {
    return;
  }
  try {
    const res = await api("/api/run/rescan", {
      method: "POST",
      body: JSON.stringify({ force_reanalyze: true }),
    });
    renderStatus(res.status);
    showToast(
      `${res.result.found} Bilder eingelesen (${res.result.reset} zur Neuanalyse markiert). Starte jetzt „Scan starten“.`
    );
  } catch (err) {
    showToast(err.message, true);
  }
});

$("btn-pause").addEventListener("click", async () => {
  await api("/api/run/pause", { method: "POST" });
  showToast("Scan wird nach dem aktuellen Bild pausiert.");
});
$("btn-resume").addEventListener("click", async () => {
  try {
    if (lastWorkerState === "paused") {
      await api("/api/run/resume", { method: "POST" });
      showToast("Scan wird fortgesetzt.");
    } else {
      await api("/api/run/start", { method: "POST", body: JSON.stringify({ retry_errors: false }) });
      showToast("Scan wird mit den ausstehenden Bildern fortgesetzt.");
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
    showToast("Fehlerhafte Bilder werden erneut geprüft.");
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
    $("badge-review").textContent = res.stats.review ?? 0;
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

  $("cfg-source-dir").value = c.source_dir || "";
  $("cfg-target-dir").value = c.target_dir || "";
  $("cfg-cat-wichtig").value = c.category_names?.wichtig || "Wichtig";
  $("cfg-cat-unwichtig").value = c.category_names?.unwichtig || "Unwichtig";
  $("cfg-cat-review").value = c.category_names?.review || "Review";

  $("cfg-strata-url").value = c.strata_base_url || "http://127.0.0.1:8080/v1";
  $("cfg-strata-api-key").value = c.strata_api_key || "";
  $("cfg-model-manual").value = c.model_name || "";

  $("cfg-folder-pattern").value = c.folder_pattern || "{category}/{year}";
  $("cfg-filename-pattern").value = c.filename_pattern || "{date}_{category}_{tag}_{orig}.{ext}";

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

  renderPreviews(data.previews);
  await loadStrataModels(false);
}

function renderPreviews(previews) {
  if (!previews) return;
  $("preview-wichtig").textContent = previews.wichtig || "–";
  $("preview-unwichtig").textContent = previews.unwichtig || "–";
  $("preview-review").textContent = previews.review || "–";
}

async function updateLivePreview() {
  try {
    const previews = await api("/api/preview-pattern", {
      method: "POST",
      body: JSON.stringify({
        folder_pattern: $("cfg-folder-pattern").value,
        filename_pattern: $("cfg-filename-pattern").value,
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

["cfg-folder-pattern", "cfg-filename-pattern", "cfg-cat-wichtig", "cfg-cat-unwichtig", "cfg-cat-review"].forEach(
  (id) => $(id).addEventListener("input", updateLivePreview)
);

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

document.querySelectorAll("[data-pick]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    const targetInput = $(btn.dataset.pick);
    try {
      const data = await api("/api/pick-folder", {
        method: "POST",
        body: JSON.stringify({
          title: btn.dataset.pick === "cfg-source-dir" ? "Quellordner wählen" : "Zielordner wählen",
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
    source_dir: $("cfg-source-dir").value.trim(),
    target_dir: $("cfg-target-dir").value.trim(),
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
    copy_mode: $("cfg-copy-mode").value,
    confidence_threshold: Number($("cfg-threshold").value),
    analysis_max_dimension: Number($("cfg-max-dim").value),
    copy_review_to_folder: $("cfg-copy-review").checked,
    skip_duplicates: $("cfg-skip-duplicates").checked,
    use_metadata_hints: $("cfg-use-metadata").checked,
    auto_classify_obvious_screenshots: $("cfg-auto-screenshots").checked,
    embed_metadata_in_copies: $("cfg-embed-metadata").checked,
    include_category_as_keyword: $("cfg-include-cat-kw").checked,
    important_examples: $("cfg-important-examples").value.trim(),
    unimportant_examples: $("cfg-unimportant-examples").value.trim(),
  };

  try {
    const res = await api("/api/config", {
      method: "PUT",
      body: JSON.stringify(payload),
    });
    currentConfig = res.config;
    renderPreviews(res.previews);
    showToast("Einstellungen gespeichert.");
  } catch (err) {
    showToast(err.message, true);
  }
});

// --- Suche & Tag-Editor ---
async function loadSearchFacets() {
  try {
    const data = await api("/api/search/facets");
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
        runSearch();
      });
      cloud.appendChild(btn);
    });
  } catch {}
}

async function runSearch() {
  const q = $("search-input").value.trim();
  const category = $("search-category").value;
  const year = $("search-year").value;
  const params = new URLSearchParams({ q, category, year, tag: activeSearchTag, limit: "120" });
  try {
    const data = await api(`/api/search?${params.toString()}`);
    searchItems = data.items || [];
    $("search-summary").textContent = `${data.total} Treffer${activeSearchTag ? ` · Tag: „${activeSearchTag}“` : ""}`;
    renderSearchGrid();
  } catch (err) {
    showToast(err.message, true);
  }
}

function renderSearchGrid() {
  const grid = $("search-grid");
  if (!searchItems.length) {
    grid.innerHTML = '<div class="empty-state">Keine passenden Bilder gefunden.</div>';
    return;
  }
  grid.innerHTML = "";
  searchItems.forEach((item) => {
    const card = document.createElement("div");
    card.className = `photo-card ${inspectedItem && inspectedItem.id === item.id ? "selected" : ""}`;
    card.addEventListener("click", () => openSearchInspector(item));

    const img = document.createElement("img");
    img.loading = "lazy";
    if (item.thumbnail_name) {
      img.src = `/api/thumbnails/${encodeURIComponent(item.thumbnail_name)}`;
    }
    img.alt = item.file_name;

    const body = document.createElement("div");
    body.className = "photo-card-body";

    const title = document.createElement("div");
    title.className = "photo-card-title";
    title.textContent = item.file_name;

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
    card.append(img, body);
    grid.appendChild(card);
  });
}

function openSearchInspector(item) {
  inspectedItem = item;
  document.querySelector(".search-layout").classList.add("with-inspector");
  $("search-inspector").classList.remove("hidden");
  $("insp-filename").textContent = item.file_name;
  $("insp-img").src = `/api/images/${item.id}/preview`;
  $("insp-keywords").value = parseKeywords(item.ai_keywords).join(", ");
  $("insp-description").value = item.ai_description || item.ai_reason || "";
  const xmpBadge = $("insp-xmp-badge");
  if (item.tags_written) {
    xmpBadge.className = "badge badge-good";
    xmpBadge.textContent = "XMP/IPTC eingebettet";
  } else {
    xmpBadge.className = "badge badge-muted";
    xmpBadge.textContent = "Nur in DB";
  }
  const parts = [];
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
  searchDebounce = setTimeout(runSearch, 250);
});
$("search-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter") runSearch();
});
$("search-category").addEventListener("change", runSearch);
$("search-year").addEventListener("change", runSearch);
$("btn-search-go").addEventListener("click", runSearch);
$("btn-search-clear").addEventListener("click", () => {
  $("search-input").value = "";
  $("search-category").value = "all";
  $("search-year").value = "";
  activeSearchTag = "";
  loadSearchFacets();
  runSearch();
});

// Init
loadConfig();
connectSSE();
