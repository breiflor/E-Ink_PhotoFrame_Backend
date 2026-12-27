// Panels dashboard, pending panel approval, panel detail, manual queue & Synology People Feed management.

import { api, esc, formatRelative, formatTime, openModal, toast } from "./api.js";
import { openCropEditor } from "./cropper.js";
import { openSynologyPickerModal } from "./synology_picker.js";

const ORIENTATION_LABELS = {
  0: "0° Landscape",
  90: "90° Portrait (CW)",
  180: "180° Flipped Landscape",
  270: "270° Portrait (CCW)",
};

const PLAYBACK_LABELS = {
  in_order: "In Order",
  shuffle: "Shuffle",
  newest_first: "Newest First",
};

function previewUrl(photoId, panel, version = "") {
  const qs = new URLSearchParams({
    orientation: String(panel?.orientation ?? 0),
    fit_mode: panel?.fit_mode ?? "crop",
    letterbox_color: panel?.letterbox_color ?? "white",
  });
  if (version) qs.set("v", version);
  return `/api/photos/${encodeURIComponent(photoId)}/preview?${qs}`;
}

function synologyPreviewUrl(panelId, itemId) {
  return `/api/panels/${encodeURIComponent(panelId)}/synology/items/${encodeURIComponent(itemId)}/preview`;
}

function formatUnixDate(ts) {
  if (!ts) return "";
  const d = new Date(Number(ts) * 1000);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
}

export async function renderPanelsView(root) {
  root.innerHTML = `<div class="muted">Loading panels…</div>`;
  const [panels, synoStatus] = await Promise.all([api("/api/panels"), api("/api/synology/status")]);
  const pending = panels.filter((p) => p.status === "pending");
  const active = panels.filter((p) => p.status !== "pending");
  const hasSynoPanel = active.some((p) => p.source_type === "synology_people");

  root.innerHTML = `
    <div class="page-header">
      <div>
        <h1>E-Ink Panels</h1>
        <p class="muted small" style="margin:0.2rem 0 0;">Manage queues, Synology family feeds, refresh schedules, quiet hours, and orientation.</p>
      </div>
      <div class="row">
        <button type="button" class="btn btn-primary" id="btn-add-panel">+ Add Panel</button>
      </div>
    </div>

    ${
      synoStatus.status === "expired" && hasSynoPanel
        ? `
      <div class="alert-warn row-between" style="margin-bottom:1rem;">
        <span class="small"><strong>Synology Photos session expired.</strong> Panels are continuing to shuffle cached family photos until you sign in again.</span>
        <a href="#settings" class="btn btn-sm btn-primary">Re-login in Settings →</a>
      </div>`
        : ""
    }

    ${
      pending.length
        ? `
      <div class="card pending-banner">
        <div class="row-between" style="margin-bottom:0.6rem;">
          <strong>New Panels Discovered via MQTT (${pending.length})</strong>
          <span class="small muted">Approve to start serving photos</span>
        </div>
        <div class="stack" style="gap:0.5rem;">
          ${pending
            .map(
              (p) => `
            <div class="row-between card" style="padding:0.65rem 0.85rem;">
              <div>
                <strong class="mono">${esc(p.name)}</strong>
                <span class="small muted"> · Last seen ${esc(formatRelative(p.last_seen_at))}</span>
              </div>
              <div class="row">
                <button type="button" class="btn btn-primary btn-sm" data-approve-panel="${esc(p.id)}">Approve</button>
                <button type="button" class="btn btn-danger btn-sm" data-dismiss-panel="${esc(p.id)}">Dismiss</button>
              </div>
            </div>
          `
            )
            .join("")}
        </div>
      </div>`
        : ""
    }

    ${
      active.length === 0
        ? `
      <div class="card" style="text-align:center; padding:2.5rem 1.5rem;">
        <h2 style="margin-top:0;">No panels configured yet</h2>
        <p class="muted">Click <strong>Add Panel</strong> with the exact <span class="mono">name</span> from your ESP32 firmware, or power on a panel to auto-discover it via MQTT.</p>
        <button type="button" class="btn btn-primary" id="btn-add-panel-empty">+ Add Your First Panel</button>
      </div>`
        : `
      <div class="grid-panels">
        ${active
          .map((p) => {
            const statusPill =
              p.last_transfer_status === "error"
                ? `<span class="pill pill-danger">Error</span>`
                : p.last_transfer_status === "ok"
                  ? `<span class="pill pill-success">Healthy</span>`
                  : `<span class="pill pill-muted">Waiting</span>`;
            const isSyno = p.source_type === "synology_people";
            const sourcePill = isSyno
              ? `<span class="pill pill-accent">Synology Feed (${p.synology_feed_count ?? 0})</span>`
              : `<span class="pill pill-muted">${p.queue_count} in queue</span>`;

            let currentImgHtml = `<span class="muted small">${p.current_image_name ? esc(p.current_image_name) : "No photo displayed yet"}</span>`;
            if (p.current_photo_id) {
              currentImgHtml = `<img src="${previewUrl(p.current_photo_id, p, p.current_photo_version || "")}" alt="${esc(p.current_image_name || "Current photo")}" loading="lazy" />`;
            } else if (p.current_synology_item_id) {
              currentImgHtml = `<img src="${synologyPreviewUrl(p.id, p.current_synology_item_id)}" alt="${esc(p.current_image_name || "Current photo")}" loading="lazy" />`;
            }

            return `
            <article class="card panel-card">
              <div class="row-between">
                <div>
                  <a href="#panel/${esc(p.id)}" style="font-weight:700; font-size:1.1rem; color:var(--text);">${esc(p.display_name)}</a>
                  <div class="small muted mono">${esc(p.name)}</div>
                </div>
                <div class="row">
                  ${sourcePill}
                  ${statusPill}
                </div>
              </div>

              <a href="#panel/${esc(p.id)}" class="panel-preview-frame">
                ${currentImgHtml}
              </a>

              <dl class="panel-meta">
                <div><dt>Refresh</dt><dd>${p.refresh_minutes} min${p.quiet_hours_enabled ? ` · Quiet ${esc(p.quiet_start)}–${esc(p.quiet_end)}` : ""}</dd></div>
                <div><dt>Playback</dt><dd>${isSyno ? "Daily Sync · Shuffle" : esc(PLAYBACK_LABELS[p.playback_mode] || p.playback_mode)}</dd></div>
                <div><dt>Last Seen</dt><dd title="${esc(formatTime(p.last_seen_at))}">${esc(formatRelative(p.last_seen_at))}</dd></div>
                <div><dt>Next Wake</dt><dd title="${esc(formatTime(p.next_expected_wake_at))}">${esc(formatRelative(p.next_expected_wake_at))}</dd></div>
              </dl>

              ${p.last_error ? `<div class="error-text small">${esc(p.last_error)}</div>` : ""}

              <div class="row-between">
                <span class="small muted">${esc(ORIENTATION_LABELS[p.orientation] || `${p.orientation}°`)}</span>
                <a href="#panel/${esc(p.id)}" class="btn btn-sm btn-primary">Manage Queue &amp; Settings →</a>
              </div>
            </article>
          `;
          })
          .join("")}
      </div>`
    }
  `;

  const openAdd = () => openAddPanelModal(() => renderPanelsView(root));
  root.querySelector("#btn-add-panel")?.addEventListener("click", openAdd);
  root.querySelector("#btn-add-panel-empty")?.addEventListener("click", openAdd);

  root.querySelectorAll("[data-approve-panel]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await api(`/api/panels/${encodeURIComponent(btn.dataset.approvePanel)}/approve`, { method: "POST" });
        toast("Panel approved", "success");
        renderPanelsView(root);
      } catch (err) {
        toast(err.message, "error");
      }
    });
  });

  root.querySelectorAll("[data-dismiss-panel]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await api(`/api/panels/${encodeURIComponent(btn.dataset.dismissPanel)}`, { method: "DELETE" });
        toast("Pending panel dismissed", "info");
        renderPanelsView(root);
      } catch (err) {
        toast(err.message, "error");
      }
    });
  });
}

function openAddPanelModal(onCreated) {
  const { modal, close } = openModal(`
    <div class="modal-header">
      <h2>Add E-Ink Panel</h2>
      <button type="button" class="btn btn-ghost btn-sm" data-close-modal>✕</button>
    </div>
    <form id="add-panel-form" class="stack">
      <div class="form-grid">
        <label class="field">
          <span>MQTT Panel Name *</span>
          <input type="text" name="name" placeholder="eink1" pattern="[A-Za-z0-9_.-]+" required />
        </label>
        <label class="field">
          <span>Display Name</span>
          <input type="text" name="display_name" placeholder="Living Room Frame" />
        </label>
        <label class="field">
          <span>Refresh Interval (minutes)</span>
          <input type="number" name="refresh_minutes" value="60" min="1" max="10080" required />
        </label>
        <label class="field">
          <span>Orientation</span>
          <select name="orientation">
            <option value="0">0° Landscape</option>
            <option value="90">90° Portrait (CW)</option>
            <option value="180">180° Flipped Landscape</option>
            <option value="270">270° Portrait (CCW)</option>
          </select>
        </label>
        <label class="field">
          <span>Fit Mode</span>
          <select name="fit_mode">
            <option value="crop">Center Crop (Fill)</option>
            <option value="letterbox">Letterbox (Fit Whole Photo)</option>
          </select>
        </label>
        <label class="field">
          <span>Playback Mode</span>
          <select name="playback_mode">
            <option value="in_order">In Order</option>
            <option value="shuffle">Shuffle</option>
            <option value="newest_first">Newest First</option>
          </select>
        </label>
      </div>
      <div class="row-between">
        <span class="small muted">Must match <span class="mono">const char* name</span> in firmware.</span>
        <div class="row">
          <button type="button" class="btn" data-close-modal>Cancel</button>
          <button type="submit" class="btn btn-primary">Create Panel</button>
        </div>
      </div>
    </form>
  `);

  modal.querySelector("#add-panel-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      await api("/api/panels", {
        method: "POST",
        body: {
          name: String(fd.get("name") || "").trim(),
          display_name: String(fd.get("display_name") || "").trim() || null,
          refresh_minutes: Number(fd.get("refresh_minutes") || 60),
          orientation: Number(fd.get("orientation") || 0),
          fit_mode: String(fd.get("fit_mode") || "crop"),
          playback_mode: String(fd.get("playback_mode") || "in_order"),
        },
      });
      toast("Panel added", "success");
      close();
      onCreated();
    } catch (err) {
      toast(err.message, "error");
    }
  });
}

// ── Panel Detail View ────────────────────────────────────────────────────────

export async function renderPanelDetailView(root, panelId, activeTab = "queue") {
  root.innerHTML = `<div class="muted">Loading panel…</div>`;
  let panel;
  try {
    panel = await api(`/api/panels/${encodeURIComponent(panelId)}`);
  } catch (err) {
    root.innerHTML = `<div class="card"><p class="error-text">${esc(err.message)}</p><a href="#panels" class="btn">← Back to Panels</a></div>`;
    return;
  }

  const refreshView = (tab = activeTab) => renderPanelDetailView(root, panelId, tab);
  const isSyno = panel.source_type === "synology_people";
  const tabCountLabel = isSyno ? `Synology Feed (${panel.synology_feed_count ?? 0})` : `Queue (${panel.queue.length})`;

  root.innerHTML = `
    <div class="page-header">
      <div>
        <a href="#panels" class="small">← All Panels</a>
        <h1 style="margin-top:0.2rem;">${esc(panel.display_name)} <span class="mono muted small">(${esc(panel.name)})</span></h1>
      </div>
      <div class="row">
        <span class="pill ${panel.last_transfer_status === "error" ? "pill-danger" : panel.last_transfer_status === "ok" ? "pill-success" : "pill-muted"}">
          ${panel.last_transfer_status === "error" ? "Transfer Error" : panel.last_transfer_status === "ok" ? "Healthy" : "Waiting for wake-up"}
        </span>
        <span class="pill pill-muted">Last seen: ${esc(formatRelative(panel.last_seen_at))}</span>
        <span class="pill pill-muted">Next wake: ${esc(formatRelative(panel.next_expected_wake_at))}</span>
      </div>
    </div>

    <div class="tabs">
      <button type="button" class="tab-btn ${activeTab === "queue" ? "active" : ""}" data-tab="queue">${tabCountLabel}</button>
      <button type="button" class="tab-btn ${activeTab === "settings" ? "active" : ""}" data-tab="settings">Panel Settings</button>
      <button type="button" class="tab-btn ${activeTab === "logs" ? "active" : ""}" data-tab="logs">Transfer Logs (${panel.logs.length})</button>
    </div>

    <div id="panel-tab-content"></div>
  `;

  root.querySelectorAll("[data-tab]").forEach((btn) => {
    btn.addEventListener("click", () => refreshView(btn.dataset.tab));
  });

  const content = root.querySelector("#panel-tab-content");
  if (activeTab === "settings") {
    renderPanelSettingsTab(content, panel, () => refreshView("settings"));
  } else if (activeTab === "logs") {
    renderPanelLogsTab(content, panel);
  } else {
    await renderPanelQueueTab(content, panel, () => refreshView("queue"));
  }
}

async function renderPanelQueueTab(container, panel, reload) {
  const isManual = panel.source_type !== "synology_people";

  container.innerHTML = `
    <div class="stack">
      <div class="card row-between">
        <div>
          <strong>Queue Source</strong>
          <div class="small muted">Choose between this panel's manual photo queue or a dedicated Synology Photos family feed.</div>
        </div>
        <div class="row">
          <button type="button" class="btn btn-sm ${isManual ? "btn-primary" : ""}" id="src-manual">Manual Queue</button>
          <button type="button" class="btn btn-sm ${!isManual ? "btn-primary" : ""}" id="src-synology">Synology People Feed</button>
        </div>
      </div>
      <div id="source-body"></div>
    </div>
  `;

  container.querySelector("#src-manual").addEventListener("click", async () => {
    if (isManual) return;
    await api(`/api/panels/${encodeURIComponent(panel.id)}`, { method: "PATCH", body: { source_type: "manual" } });
    reload();
  });
  container.querySelector("#src-synology").addEventListener("click", async () => {
    if (!isManual) return;
    await api(`/api/panels/${encodeURIComponent(panel.id)}`, { method: "PATCH", body: { source_type: "synology_people" } });
    reload();
  });

  const body = container.querySelector("#source-body");
  if (isManual) {
    renderManualQueueBody(body, panel, reload);
  } else {
    await renderSynologyFeedBody(body, panel, reload);
  }
}

// ── Synology People Feed Tab ─────────────────────────────────────────────────

async function renderSynologyFeedBody(container, panel, reload) {
  container.innerHTML = `<div class="muted">Loading Synology feed…</div>`;
  const [synoStatus, people, feedData, allPanels] = await Promise.all([
    api("/api/synology/status"),
    api("/api/synology/people"),
    api(`/api/panels/${encodeURIComponent(panel.id)}/synology/items`),
    api("/api/panels"),
  ]);

  const cfg = feedData.source_config || {};
  const selectedPeople = new Set((cfg.person_ids || []).map((n) => Number(n)));
  const items = feedData.items || [];
  const exclusions = feedData.exclusions || [];
  const manualPanels = allPanels.filter((p) => p.status === "active" && p.source_type === "manual");

  container.innerHTML = `
    <div class="stack">
      ${
        !synoStatus.connected
          ? `
        <div class="alert-warn row-between">
          <div class="small">
            ${
              synoStatus.status === "expired"
                ? `<strong>Synology session expired.</strong> This frame continues shuffling the ${items.length} cached photos below. Sign in again in Settings to sync new photos.`
                : `<strong>Synology Photos is not connected yet.</strong> Connect your local NAS in Settings to pick family members and sync Shared Space photos.`
            }
          </div>
          <a href="#settings" class="btn btn-sm btn-primary">Open Settings →</a>
        </div>`
          : ""
      }

      <form id="syno-feed-config-form" class="card stack">
        <div class="row-between">
          <div>
            <h3 style="margin:0;">Family People Selection (Shared Space)</h3>
            <p class="small muted" style="margin:0.2rem 0 0;">Daily sync runs at <strong>${esc(synoStatus.sync_time || "03:00")}</strong>; frames shuffle across the latest synced photos.</p>
          </div>
          <div class="row">
            <button type="button" class="btn btn-sm" id="btn-refresh-people" ${synoStatus.connected ? "" : "disabled"}>↻ Refresh People</button>
            <button type="button" class="btn btn-sm" id="btn-sync-panel-now" ${synoStatus.connected ? "" : "disabled"}>Sync Now</button>
          </div>
        </div>

        ${
          people.length === 0
            ? `<p class="muted small" style="margin:0;">No recognized people cached yet. Connect Synology Photos in Settings and click <strong>Refresh People</strong>.</p>`
            : `
          <div class="stack" style="gap:0.65rem;">
            <div>
              <div class="small muted" style="margin-bottom:0.35rem; font-weight:600;">Selected Family Members (<span id="selected-people-count">${selectedPeople.size}</span>)</div>
              <div class="person-chip-grid" id="selected-people-bar"></div>
            </div>

            <div class="people-search-row">
              <input type="search" id="people-search-input" class="people-search-input" placeholder="Search people by name…" autocomplete="off" />
              <span id="people-match-count" class="small muted"></span>
              <button type="button" id="btn-clear-people-search" class="btn btn-sm hidden">Clear</button>
            </div>

            <div class="people-picker-scroll">
              <div class="person-chip-grid" id="people-chips"></div>
            </div>
          </div>`
        }

        <div class="form-grid">
          <label class="field">
            <span>People Match Rule</span>
            <select name="match_mode">
              <option value="or" ${cfg.match_mode !== "and" ? "selected" : ""}>Any selected person (OR)</option>
              <option value="and" ${cfg.match_mode === "and" ? "selected" : ""}>All selected together (AND)</option>
            </select>
          </label>
          <label class="field">
            <span>Latest N Photos to Keep</span>
            <input type="number" name="max_items" value="${cfg.max_items ?? 30}" min="1" max="200" required />
          </label>
          <label class="field">
            <span>Orientation Filter</span>
            <select name="orientation_filter">
              <option value="both" ${cfg.orientation_filter === "both" ? "selected" : ""}>Both Landscape &amp; Portrait</option>
              <option value="landscape" ${cfg.orientation_filter === "landscape" ? "selected" : ""}>Landscape Photos Only</option>
              <option value="portrait" ${cfg.orientation_filter === "portrait" ? "selected" : ""}>Portrait Photos Only</option>
            </select>
          </label>
          <label class="field">
            <span>Burst Duplicate Filter</span>
            <select name="burst_dedup_seconds">
              <option value="0" ${(cfg.burst_dedup_seconds ?? 120) === 0 ? "selected" : ""}>Off (Keep All Shots)</option>
              <option value="60" ${(cfg.burst_dedup_seconds ?? 120) === 60 ? "selected" : ""}>1 min window</option>
              <option value="120" ${(cfg.burst_dedup_seconds ?? 120) === 120 ? "selected" : ""}>2 min (Recommended)</option>
              <option value="300" ${(cfg.burst_dedup_seconds ?? 120) === 300 ? "selected" : ""}>5 min window</option>
            </select>
          </label>
        </div>

        <div class="row-between">
          <label class="checkbox-row small">
            <input type="checkbox" name="face_safe_framing" ${cfg.face_safe_framing !== false ? "checked" : ""} />
            <span><strong>Face-safe full-FOV framing</strong> (no zoom-in; slides crop to keep faces uncut &amp; auto-letterboxes if needed)</span>
          </label>
          <button type="submit" class="btn btn-primary" id="btn-save-syno-cfg">Save &amp; Sync Feed</button>
        </div>
      </form>

      <div class="stack">
        <div class="row-between">
          <h3 style="margin:0;">Synced Family Feed (${items.length} cached)</h3>
          <span class="small muted">Exact 7-color E-Ink framing preview as sent to this frame</span>
        </div>

        ${
          items.length === 0
            ? `<div class="card muted" style="text-align:center; padding:2rem;">No synced photos yet. Select one or more family members above and click <strong>Save &amp; Sync Feed</strong>.</div>`
            : `
          <div class="grid-photos">
            ${items
              .map(
                (it) => `
              <article class="card photo-card">
                <div class="photo-thumb-wrap" style="cursor:default;">
                  <img src="${synologyPreviewUrl(panel.id, it.item_id)}" alt="${esc(it.filename)}" loading="lazy" />
                </div>
                <div class="photo-title" title="${esc(it.filename)}">${esc(it.filename)}</div>
                <div class="row" style="gap:0.3rem;">
                  ${it.taken_at ? `<span class="small muted">${esc(formatUnixDate(it.taken_at))}</span>` : ""}
                  <span class="pill ${it.framing_mode === "letterbox" ? "pill-warn" : "pill-muted"}">
                    ${it.framing_mode === "letterbox" ? "Auto-Letterbox" : "Face-Safe Crop"}
                  </span>
                  ${it.in_library ? `<span class="pill pill-success">In Library</span>` : ""}
                </div>
                <div class="row-between" style="margin-top:auto;">
                  <button type="button" class="btn btn-sm btn-primary" data-import-syno="${it.item_id}" data-import-name="${esc(it.filename)}">
                    ${it.in_library ? "Add to Panels…" : "Save to Library"}
                  </button>
                  <button type="button" class="btn btn-danger btn-sm" data-hide-syno="${it.item_id}">Hide</button>
                </div>
              </article>
            `
              )
              .join("")}
          </div>`
        }

        ${
          exclusions.length
            ? `
          <details class="card">
            <summary style="cursor:pointer; font-weight:600;">Hidden Photos for This Panel (${exclusions.length})</summary>
            <div class="stack" style="margin-top:0.75rem; gap:0.45rem;">
              ${exclusions
                .map(
                  (ex) => `
                <div class="row-between small">
                  <span>${esc(ex.filename || `Item #${ex.item_id}`)} <span class="muted">· hidden ${esc(formatRelative(ex.excluded_at))}</span></span>
                  <button type="button" class="btn btn-sm" data-restore-syno="${ex.item_id}">Restore</button>
                </div>
              `
                )
                .join("")}
            </div>
          </details>`
            : ""
        }
      </div>
    </div>
  `;

  // Interactive searchable people picker (keeps mobile controls immediately accessible)
  if (people.length > 0) {
    const peopleById = new Map(people.map((p) => [Number(p.person_id), p]));
    const selectedBar = container.querySelector("#selected-people-bar");
    const selectedCount = container.querySelector("#selected-people-count");
    const chipsContainer = container.querySelector("#people-chips");
    const searchInput = container.querySelector("#people-search-input");
    const matchCount = container.querySelector("#people-match-count");
    const clearBtn = container.querySelector("#btn-clear-people-search");

    const renderPersonChip = (person, isSel, removable = false) => {
      const pid = Number(person.person_id);
      const initial = (person.name || "?").trim().charAt(0).toUpperCase();
      return `
        <button type="button" class="person-chip ${isSel ? "selected" : ""}" data-person-id="${pid}">
          <span class="person-avatar">
            ${
              synoStatus.connected
                ? `<img src="/api/synology/person-thumb/${pid}" alt="" loading="lazy" onerror="this.remove()" />`
                : ""
            }
            <span>${esc(initial)}</span>
          </span>
          <span>${esc(person.name)}</span>
          <span class="small muted">(${person.item_count})</span>
          ${removable ? `<span class="small muted" style="margin-left:0.15rem;">✕</span>` : ""}
        </button>
      `;
    };

    const renderPeopleUi = () => {
      const q = (searchInput.value || "").trim().toLowerCase();
      clearBtn.classList.toggle("hidden", !q);
      selectedCount.textContent = String(selectedPeople.size);

      // Selected chips summary bar
      const selList = Array.from(selectedPeople)
        .map((pid) => peopleById.get(pid))
        .filter(Boolean);
      selectedBar.innerHTML = selList.length
        ? selList.map((p) => renderPersonChip(p, true, true)).join("")
        : `<span class="small muted">None selected yet — tap a name below.</span>`;

      // Filtered picker list
      const matches = q
        ? people.filter((p) => (p.name || "").toLowerCase().includes(q))
        : people;
      matchCount.textContent = q
        ? `${matches.length} of ${people.length}`
        : `${people.length} people`;
      chipsContainer.innerHTML = matches.length
        ? matches.map((p) => renderPersonChip(p, selectedPeople.has(Number(p.person_id)), false)).join("")
        : `<span class="small muted">No matching names for "${esc(searchInput.value.trim())}".</span>`;
    };

    const togglePerson = (e) => {
      const chip = e.target.closest("[data-person-id]");
      if (!chip) return;
      const pid = Number(chip.dataset.personId);
      if (selectedPeople.has(pid)) selectedPeople.delete(pid);
      else selectedPeople.add(pid);
      renderPeopleUi();
    };

    selectedBar.addEventListener("click", togglePerson);
    chipsContainer.addEventListener("click", togglePerson);
    searchInput.addEventListener("input", renderPeopleUi);
    clearBtn.addEventListener("click", () => {
      searchInput.value = "";
      renderPeopleUi();
      searchInput.focus();
    });
    renderPeopleUi();
  }

  // Refresh people list from NAS
  container.querySelector("#btn-refresh-people")?.addEventListener("click", async (e) => {
    const btn = e.target;
    btn.disabled = true;
    try {
      const refreshed = await api("/api/synology/people?refresh=true");
      toast(`Loaded ${refreshed.length} people from Synology Shared Space`, "success");
      reload();
    } catch (err) {
      toast(err.message, "error");
      btn.disabled = false;
    }
  });

  // Sync now button
  container.querySelector("#btn-sync-panel-now")?.addEventListener("click", async (e) => {
    const btn = e.target;
    btn.disabled = true;
    btn.textContent = "Syncing…";
    try {
      const res = await api(`/api/panels/${encodeURIComponent(panel.id)}/synology/sync`, { method: "POST" });
      toast(`Synced ${res.synced} photos (skipped ${res.skipped_burst} bursts, ${res.skipped_raw} RAW)`, "success");
      reload();
    } catch (err) {
      toast(err.message, "error");
      btn.disabled = false;
      btn.textContent = "Sync Now";
    }
  });

  // Save config & sync
  container.querySelector("#syno-feed-config-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = container.querySelector("#btn-save-syno-cfg");
    btn.disabled = true;
    const fd = new FormData(e.target);
    const source_config = {
      person_ids: Array.from(selectedPeople),
      match_mode: String(fd.get("match_mode") || "or"),
      max_items: Number(fd.get("max_items") || 30),
      orientation_filter: String(fd.get("orientation_filter") || "both"),
      burst_dedup_seconds: Number(fd.get("burst_dedup_seconds") || 0),
      face_safe_framing: fd.get("face_safe_framing") === "on",
    };
    try {
      await api(`/api/panels/${encodeURIComponent(panel.id)}`, {
        method: "PATCH",
        body: { source_config },
      });
      if (synoStatus.connected && source_config.person_ids.length > 0) {
        btn.textContent = "Syncing…";
        const res = await api(`/api/panels/${encodeURIComponent(panel.id)}/synology/sync`, { method: "POST" });
        toast(`Saved & synced ${res.synced} family photo(s)`, "success");
      } else {
        toast("Feed configuration saved", "success");
      }
      reload();
    } catch (err) {
      toast(err.message, "error");
      btn.disabled = false;
      btn.textContent = "Save & Sync Feed";
    }
  });

  // Hide photo from this frame
  container.querySelectorAll("[data-hide-syno]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await api(
          `/api/panels/${encodeURIComponent(panel.id)}/synology/items/${encodeURIComponent(btn.dataset.hideSyno)}/exclude`,
          { method: "POST" }
        );
        toast("Photo hidden from this panel (Synology Photos unchanged)");
        reload();
      } catch (err) {
        toast(err.message, "error");
      }
    });
  });

  // Restore hidden photo
  container.querySelectorAll("[data-restore-syno]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await api(
          `/api/panels/${encodeURIComponent(panel.id)}/synology/exclusions/${encodeURIComponent(btn.dataset.restoreSyno)}`,
          { method: "DELETE" }
        );
        toast("Photo restored — click Sync Now to re-include if in latest N", "success");
        reload();
      } catch (err) {
        toast(err.message, "error");
      }
    });
  });

  // Save to Library modal
  container.querySelectorAll("[data-import-syno]").forEach((btn) => {
    btn.addEventListener("click", () => {
      openSynologyImportModal(Number(btn.dataset.importSyno), btn.dataset.importName || "", manualPanels, reload);
    });
  });
}

function openSynologyImportModal(itemId, filename, manualPanels, onDone) {
  const { modal, close } = openModal(`
    <div class="modal-header">
      <h2>Save to Photo Library</h2>
      <button type="button" class="btn btn-ghost btn-sm" data-close-modal>✕</button>
    </div>
    <form id="syno-import-form" class="stack">
      <p class="small muted" style="margin:0;">
        Copy <strong>${esc(filename)}</strong> into your permanent Photo Library so you can edit its crop or add it to static frames' queues.
      </p>
      ${
        manualPanels.length
          ? `
        <div class="stack" style="gap:0.45rem;">
          <strong class="small">Also add to manual panel queues (optional):</strong>
          ${manualPanels
            .map(
              (p) => `
            <label class="checkbox-row small">
              <input type="checkbox" name="panel_id" value="${esc(p.id)}" />
              <span>${esc(p.display_name)} <span class="mono muted">(${esc(p.name)})</span></span>
            </label>
          `
            )
            .join("")}
        </div>`
          : `<p class="small muted" style="margin:0;">Will be saved to your Photo Library.</p>`
      }
      <div class="row-between">
        <button type="button" class="btn" data-close-modal>Cancel</button>
        <button type="submit" class="btn btn-primary" id="btn-confirm-import">Save to Library</button>
      </div>
    </form>
  `);

  modal.querySelector("#syno-import-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = modal.querySelector("#btn-confirm-import");
    btn.disabled = true;
    btn.textContent = "Saving…";
    const panelIds = Array.from(modal.querySelectorAll('input[name="panel_id"]:checked')).map((el) => el.value);
    try {
      const res = await api(`/api/synology/items/${encodeURIComponent(itemId)}/import`, {
        method: "POST",
        body: { panel_ids: panelIds },
      });
      toast(
        res.created ? "Saved to Photo Library!" : "Already in Photo Library — updated panel queues",
        "success"
      );
      close();
      onDone();
    } catch (err) {
      toast(err.message, "error");
      btn.disabled = false;
      btn.textContent = "Save to Library";
    }
  });
}

// ── Manual Queue Body ────────────────────────────────────────────────────────

function renderManualQueueBody(container, panel, reload) {
  const pinnedPhoto = panel.queue.find((p) => p.id === panel.pinned_photo_id);
  const nextPhoto = panel.queue.find((p) => p.id === panel.next_photo_id);
  const portraitMode = panel.orientation === 90 || panel.orientation === 270;

  container.innerHTML = `
    <div class="stack">
      <div class="card row-between">
        <div class="row">
          <label class="row small">
            <strong class="muted">Playback:</strong>
            <select id="playback-mode-select" style="padding:0.35rem 0.6rem; border-radius:6px; border:1px solid var(--border); background:var(--bg);">
              <option value="in_order" ${panel.playback_mode === "in_order" ? "selected" : ""}>In Order</option>
              <option value="shuffle" ${panel.playback_mode === "shuffle" ? "selected" : ""}>Shuffle (No Repeats)</option>
              <option value="newest_first" ${panel.playback_mode === "newest_first" ? "selected" : ""}>Newest First</option>
            </select>
          </label>
        </div>
        <div class="row">
          <label class="btn btn-sm">
            ↑ Upload to This Panel
            <input type="file" id="quick-panel-upload" accept="image/*,.heic,.heif" multiple class="hidden" />
          </label>
          <button type="button" class="btn btn-sm" id="btn-pick-synology-panel">☁ Pick from Synology</button>
          <button type="button" class="btn btn-primary btn-sm" id="btn-pick-library">+ Add from Library</button>
        </div>
      </div>

      ${
        panel.pinned_photo_id || panel.next_photo_id
          ? `
        <div class="card row-between" style="border-color:var(--accent); background:var(--accent-soft);">
          <div class="small">
            ${panel.pinned_photo_id ? `<div><strong>Pinned:</strong> ${esc(pinnedPhoto?.title || panel.pinned_photo_id)} (panel will keep showing this photo)</div>` : ""}
            ${panel.next_photo_id ? `<div><strong>Queued Next:</strong> ${esc(nextPhoto?.title || panel.next_photo_id)} (plays once on next wake-up)</div>` : ""}
          </div>
          <div class="row">
            ${panel.pinned_photo_id ? `<button type="button" class="btn btn-sm" id="btn-clear-pin">Unpin</button>` : ""}
            ${panel.next_photo_id ? `<button type="button" class="btn btn-sm" id="btn-clear-next">Clear Next</button>` : ""}
          </div>
        </div>`
          : ""
      }

      ${
        panel.queue.length === 0
          ? `
        <div class="card" style="text-align:center; padding:2rem;">
          <p class="muted" style="margin-top:0;">This panel's queue is empty. Upload photos, pick from Synology Photos, or add from your library.</p>
          <div class="row" style="justify-content:center;">
            <button type="button" class="btn" id="btn-pick-synology-empty">☁ Pick from Synology</button>
            <button type="button" class="btn btn-primary" id="btn-pick-library-empty">+ Add from Library</button>
          </div>
        </div>`
          : `
        <div class="small muted">Drag rows (or use ↑ / ↓) to reorder the queue.</div>
        <div class="queue-list" id="queue-list">
          ${panel.queue
            .map((photo, idx) => {
              const isCurrent = panel.current_photo_id === photo.id;
              const isPinned = panel.pinned_photo_id === photo.id;
              const isNext = panel.next_photo_id === photo.id;
              return `
              <div class="queue-item" draggable="true" data-photo-id="${esc(photo.id)}" data-index="${idx}">
                <span class="drag-handle" title="Drag to reorder">⋮⋮</span>
                <img class="queue-thumb" src="${previewUrl(photo.id, panel, photo.preview_version || "")}" alt="${esc(photo.title)}" loading="lazy" />
                <div class="queue-info">
                  <div class="queue-title">${esc(photo.title)}</div>
                  <div class="row" style="margin-top:0.2rem; gap:0.3rem;">
                    <span class="small muted">#${idx + 1}</span>
                    ${isCurrent ? `<span class="pill pill-success">On Display</span>` : ""}
                    ${isPinned ? `<span class="pill pill-accent">Pinned</span>` : ""}
                    ${isNext ? `<span class="pill pill-warn">Up Next</span>` : ""}
                  </div>
                </div>
                <div class="queue-actions">
                  <button type="button" class="btn btn-sm" data-move-up="${idx}" ${idx === 0 ? "disabled" : ""} title="Move up">↑</button>
                  <button type="button" class="btn btn-sm" data-move-down="${idx}" ${idx === panel.queue.length - 1 ? "disabled" : ""} title="Move down">↓</button>
                  <button type="button" class="btn btn-sm" data-show-next="${esc(photo.id)}">Show Next</button>
                  <button type="button" class="btn btn-sm ${isPinned ? "btn-primary" : ""}" data-toggle-pin="${esc(photo.id)}">${isPinned ? "Unpin" : "Pin"}</button>
                  <button type="button" class="btn btn-sm" data-crop-photo="${esc(photo.id)}">Crop</button>
                  <button type="button" class="btn btn-danger btn-sm" data-remove-photo="${esc(photo.id)}">Remove</button>
                </div>
              </div>
            `;
            })
            .join("")}
        </div>`
      }
    </div>
  `;

  container.querySelector("#playback-mode-select")?.addEventListener("change", async (e) => {
    try {
      await api(`/api/panels/${encodeURIComponent(panel.id)}`, {
        method: "PATCH",
        body: { playback_mode: e.target.value },
      });
      toast("Playback mode updated", "success");
      reload();
    } catch (err) {
      toast(err.message, "error");
    }
  });

  container.querySelector("#btn-clear-pin")?.addEventListener("click", async () => {
    await api(`/api/panels/${encodeURIComponent(panel.id)}`, { method: "PATCH", body: { clear_pin: true } });
    reload();
  });
  container.querySelector("#btn-clear-next")?.addEventListener("click", async () => {
    await api(`/api/panels/${encodeURIComponent(panel.id)}`, { method: "PATCH", body: { clear_next: true } });
    reload();
  });

  container.querySelector("#quick-panel-upload")?.addEventListener("change", async (e) => {
    const files = Array.from(e.target.files || []);
    if (!files.length) return;
    const fd = new FormData();
    files.forEach((f) => fd.append("files", f));
    fd.append("panel_ids", JSON.stringify([panel.id]));
    try {
      toast(`Uploading ${files.length} photo(s)…`);
      const res = await api("/api/photos/upload", { method: "POST", body: fd });
      toast(`Added ${res.uploaded.length} photo(s) to queue`, "success");
      reload();
    } catch (err) {
      toast(err.message, "error");
    }
  });

  const openPicker = () => openLibraryPickerModal(panel, reload);
  const openSynoPicker = () => openSynologyPickerModal({ targetPanel: panel, onImported: reload });
  container.querySelector("#btn-pick-library")?.addEventListener("click", openPicker);
  container.querySelector("#btn-pick-library-empty")?.addEventListener("click", openPicker);
  container.querySelector("#btn-pick-synology-panel")?.addEventListener("click", openSynoPicker);
  container.querySelector("#btn-pick-synology-empty")?.addEventListener("click", openSynoPicker);

  container.querySelectorAll("[data-show-next]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await api(`/api/panels/${encodeURIComponent(panel.id)}`, {
        method: "PATCH",
        body: { next_photo_id: btn.dataset.showNext },
      });
      toast("Scheduled to display on next wake-up", "success");
      reload();
    });
  });

  container.querySelectorAll("[data-toggle-pin]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const pid = btn.dataset.togglePin;
      const body = panel.pinned_photo_id === pid ? { clear_pin: true } : { pinned_photo_id: pid };
      await api(`/api/panels/${encodeURIComponent(panel.id)}`, { method: "PATCH", body });
      toast(body.clear_pin ? "Photo unpinned" : "Photo pinned to panel", "success");
      reload();
    });
  });

  container.querySelectorAll("[data-crop-photo]").forEach((btn) => {
    btn.addEventListener("click", () => {
      openCropEditor(btn.dataset.cropPhoto, {
        initialMode: portraitMode ? "portrait" : "landscape",
        onSaved: () => reload(),
      });
    });
  });

  container.querySelectorAll("[data-remove-photo]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      await api(`/api/panels/${encodeURIComponent(panel.id)}/queue/${encodeURIComponent(btn.dataset.removePhoto)}`, {
        method: "DELETE",
      });
      toast("Removed from queue");
      reload();
    });
  });

  const saveOrder = async (ids) => {
    await api(`/api/panels/${encodeURIComponent(panel.id)}/queue/order`, {
      method: "PUT",
      body: { photo_ids: ids },
    });
    reload();
  };

  container.querySelectorAll("[data-move-up]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const i = Number(btn.dataset.moveUp);
      if (i <= 0) return;
      const ids = panel.queue.map((p) => p.id);
      [ids[i - 1], ids[i]] = [ids[i], ids[i - 1]];
      saveOrder(ids);
    });
  });

  container.querySelectorAll("[data-move-down]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const i = Number(btn.dataset.moveDown);
      if (i >= panel.queue.length - 1) return;
      const ids = panel.queue.map((p) => p.id);
      [ids[i], ids[i + 1]] = [ids[i + 1], ids[i]];
      saveOrder(ids);
    });
  });

  const listEl = container.querySelector("#queue-list");
  if (listEl) {
    let draggedId = null;
    listEl.querySelectorAll(".queue-item").forEach((item) => {
      item.addEventListener("dragstart", () => {
        draggedId = item.dataset.photoId;
        item.classList.add("dragging");
      });
      item.addEventListener("dragend", () => {
        item.classList.remove("dragging");
        listEl.querySelectorAll(".drag-over").forEach((el) => el.classList.remove("drag-over"));
      });
      item.addEventListener("dragover", (e) => {
        e.preventDefault();
        if (item.dataset.photoId !== draggedId) item.classList.add("drag-over");
      });
      item.addEventListener("dragleave", () => item.classList.remove("drag-over"));
      item.addEventListener("drop", (e) => {
        e.preventDefault();
        item.classList.remove("drag-over");
        const targetId = item.dataset.photoId;
        if (!draggedId || draggedId === targetId) return;
        const ids = panel.queue.map((p) => p.id).filter((id) => id !== draggedId);
        const targetIdx = ids.indexOf(targetId);
        ids.splice(targetIdx, 0, draggedId);
        saveOrder(ids);
      });
    });
  }
}

async function openLibraryPickerModal(panel, onAdded) {
  const photos = await api("/api/photos");
  const existing = new Set(panel.queue.map((p) => p.id));
  const available = photos.filter((p) => !existing.has(p.id));
  const selected = new Set();

  const { modal, close } = openModal(
    `
    <div class="modal-header">
      <h2>Add Photos to ${esc(panel.display_name)}</h2>
      <button type="button" class="btn btn-ghost btn-sm" data-close-modal>✕</button>
    </div>
    ${
      available.length === 0
        ? `<p class="muted">All library photos are already in this panel's queue (or your library is empty).</p>`
        : `
      <div class="grid-photos" style="max-height:55vh; overflow-y:auto; padding:0.25rem;">
        ${available
          .map(
            (p) => `
          <label class="card photo-card" style="cursor:pointer;" data-pick-card="${esc(p.id)}">
            <div class="photo-thumb-wrap">
              <img src="${previewUrl(p.id, panel, p.preview_version || "")}" alt="${esc(p.title)}" loading="lazy" />
              <input type="checkbox" class="photo-select-cb" value="${esc(p.id)}" />
            </div>
            <div class="photo-title">${esc(p.title)}</div>
          </label>
        `
          )
          .join("")}
      </div>
      <div class="row-between" style="margin-top:1rem;">
        <span id="pick-count" class="small muted">0 selected</span>
        <div class="row">
          <button type="button" class="btn" data-close-modal>Cancel</button>
          <button type="button" class="btn btn-primary" id="btn-confirm-pick" disabled>Add Selected</button>
        </div>
      </div>`
    }
    `,
    { wide: true }
  );

  const countEl = modal.querySelector("#pick-count");
  const confirmBtn = modal.querySelector("#btn-confirm-pick");
  modal.querySelectorAll(".photo-select-cb").forEach((cb) => {
    cb.addEventListener("change", () => {
      const card = cb.closest(".photo-card");
      if (cb.checked) {
        selected.add(cb.value);
        card?.classList.add("selected");
      } else {
        selected.delete(cb.value);
        card?.classList.remove("selected");
      }
      if (countEl) countEl.textContent = `${selected.size} selected`;
      if (confirmBtn) confirmBtn.disabled = selected.size === 0;
    });
  });

  confirmBtn?.addEventListener("click", async () => {
    confirmBtn.disabled = true;
    try {
      await api(`/api/panels/${encodeURIComponent(panel.id)}/queue`, {
        method: "POST",
        body: { photo_ids: Array.from(selected) },
      });
      toast(`Added ${selected.size} photo(s) to queue`, "success");
      close();
      onAdded();
    } catch (err) {
      toast(err.message, "error");
      confirmBtn.disabled = false;
    }
  });
}

function renderPanelSettingsTab(container, panel, reload) {
  container.innerHTML = `
    <div class="stack">
      <form id="panel-settings-form" class="card stack">
        <h3 style="margin:0;">Display &amp; Schedule Settings</h3>
        <div class="form-grid">
          <label class="field">
            <span>Display Name</span>
            <input type="text" name="display_name" value="${esc(panel.display_name)}" required />
          </label>
          <label class="field">
            <span>Refresh Interval (minutes)</span>
            <input type="number" name="refresh_minutes" value="${panel.refresh_minutes}" min="1" max="10080" required />
          </label>
          <label class="field">
            <span>Orientation</span>
            <select name="orientation">
              <option value="0" ${panel.orientation === 0 ? "selected" : ""}>0° Landscape (800×480)</option>
              <option value="90" ${panel.orientation === 90 ? "selected" : ""}>90° Portrait CW (480×800)</option>
              <option value="180" ${panel.orientation === 180 ? "selected" : ""}>180° Flipped Landscape</option>
              <option value="270" ${panel.orientation === 270 ? "selected" : ""}>270° Portrait CCW (480×800)</option>
            </select>
          </label>
          <label class="field">
            <span>Fit Mode</span>
            <select name="fit_mode">
              <option value="crop" ${panel.fit_mode === "crop" ? "selected" : ""}>Center Crop (Fill Screen)</option>
              <option value="letterbox" ${panel.fit_mode === "letterbox" ? "selected" : ""}>Letterbox (Fit Entire Photo)</option>
            </select>
          </label>
          <label class="field">
            <span>Letterbox Background</span>
            <select name="letterbox_color">
              <option value="white" ${panel.letterbox_color === "white" ? "selected" : ""}>White</option>
              <option value="black" ${panel.letterbox_color === "black" ? "selected" : ""}>Black</option>
            </select>
          </label>
        </div>

        <hr style="border:none; border-top:1px solid var(--border); width:100%;" />

        <div>
          <label class="checkbox-row">
            <input type="checkbox" name="quiet_hours_enabled" ${panel.quiet_hours_enabled ? "checked" : ""} />
            <strong>Enable Quiet Hours (save battery overnight)</strong>
          </label>
          <p class="small muted" style="margin:0.25rem 0 0.75rem;">
            When the next refresh would occur during quiet hours, the backend automatically extends sleep until the quiet period ends.
          </p>
          <div class="form-grid" style="max-width:440px;">
            <label class="field">
              <span>Quiet Start</span>
              <input type="time" name="quiet_start" value="${esc(panel.quiet_start)}" required />
            </label>
            <label class="field">
              <span>Quiet End</span>
              <input type="time" name="quiet_end" value="${esc(panel.quiet_end)}" required />
            </label>
          </div>
        </div>

        <div class="row-between">
          <span class="small muted">Changes apply on the panel's very next wake-up.</span>
          <button type="submit" class="btn btn-primary">Save Panel Settings</button>
        </div>
      </form>

      <div class="card row-between" style="border-color:var(--danger);">
        <div>
          <strong style="color:var(--danger);">Delete Panel</strong>
          <div class="small muted">Removes this panel and its queue. Uploaded photos remain in your library.</div>
        </div>
        <button type="button" class="btn btn-danger" id="btn-delete-panel">Delete Panel</button>
      </div>
    </div>
  `;

  container.querySelector("#panel-settings-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      await api(`/api/panels/${encodeURIComponent(panel.id)}`, {
        method: "PATCH",
        body: {
          display_name: String(fd.get("display_name") || "").trim(),
          refresh_minutes: Number(fd.get("refresh_minutes") || 60),
          orientation: Number(fd.get("orientation") || 0),
          fit_mode: String(fd.get("fit_mode") || "crop"),
          letterbox_color: String(fd.get("letterbox_color") || "white"),
          quiet_hours_enabled: fd.get("quiet_hours_enabled") === "on",
          quiet_start: String(fd.get("quiet_start") || "22:00"),
          quiet_end: String(fd.get("quiet_end") || "07:00"),
        },
      });
      toast("Panel settings saved", "success");
      reload();
    } catch (err) {
      toast(err.message, "error");
    }
  });

  container.querySelector("#btn-delete-panel").addEventListener("click", async () => {
    if (!confirm(`Delete panel "${panel.display_name}" (${panel.name})?`)) return;
    try {
      await api(`/api/panels/${encodeURIComponent(panel.id)}`, { method: "DELETE" });
      toast("Panel deleted");
      window.location.hash = "#panels";
    } catch (err) {
      toast(err.message, "error");
    }
  });
}

function renderPanelLogsTab(container, panel) {
  if (!panel.logs.length) {
    container.innerHTML = `<div class="card muted">No MQTT transfers recorded yet for this panel.</div>`;
    return;
  }
  container.innerHTML = `
    <div class="card table-wrap">
      <table>
        <thead>
          <tr>
            <th>Started</th>
            <th>Image</th>
            <th>Status</th>
            <th>Sleep Sent</th>
            <th>Details</th>
          </tr>
        </thead>
        <tbody>
          ${panel.logs
            .map(
              (log) => `
            <tr>
              <td>${esc(formatTime(log.started_at))}</td>
              <td>${esc(log.image_name)}</td>
              <td>
                <span class="pill ${log.status === "ok" ? "pill-success" : log.status === "in_progress" ? "pill-accent" : "pill-danger"}">
                  ${esc(log.status)}
                </span>
              </td>
              <td>${log.refresh_sent_minutes != null ? `${log.refresh_sent_minutes} min` : "—"}</td>
              <td class="small muted">${esc(log.error_message || "")}</td>
            </tr>
          `
            )
            .join("")}
        </tbody>
      </table>
    </div>
  `;
}
