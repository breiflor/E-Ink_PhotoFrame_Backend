// Reusable Synology Photos (Shared Space) Browser & Multi-Select Picker Modal.

import { api, esc, openModal, toast } from "./api.js";

function formatUnixDate(ts) {
  if (!ts) return "";
  const d = new Date(Number(ts) * 1000);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
}

function browseThumbUrl(item) {
  const qs = new URLSearchParams({ size: "m" });
  if (item.thumb_cache_key) qs.set("cache_key", item.thumb_cache_key);
  return `/api/synology/browse/thumb/${encodeURIComponent(item.thumb_unit_id || item.item_id)}?${qs}`;
}

export async function openSynologyPickerModal({
  targetPanel = null,
  activePanels = [],
  onImported = null,
} = {}) {
  const [synoStatus, people] = await Promise.all([
    api("/api/synology/status"),
    api("/api/synology/people").catch(() => []),
  ]);

  const manualPanels = activePanels.filter((p) => p.status === "active");

  if (!synoStatus.connected) {
    const { close } = openModal(`
      <div class="modal-header">
        <h2>Pick from Synology Photos</h2>
        <button type="button" class="btn btn-ghost btn-sm" data-close-modal>✕</button>
      </div>
      <div class="stack">
        <div class="alert-warn small">
          ${
            synoStatus.status === "expired"
              ? "<strong>Your Synology DSM session expired.</strong> Sign in again in Settings to browse and import photos."
              : "<strong>Synology Photos is not connected yet.</strong> Connect your local NAS in Settings first."
          }
        </div>
        <div class="row-between">
          <button type="button" class="btn" data-close-modal>Close</button>
          <a href="#settings" class="btn btn-primary" id="btn-go-syno-settings">Open Settings →</a>
        </div>
      </div>
    `);
    document.getElementById("btn-go-syno-settings")?.addEventListener("click", close);
    return;
  }

  const selectedPeople = new Set();
  const selectedItems = new Map(); // item_id -> item metadata
  let matchMode = "or";
  let loadedItems = [];
  let nextOffset = 0;
  let hasMore = false;
  let loading = false;
  let requestSeq = 0;

  const { modal, close } = openModal(
    `
    <div class="modal-header">
      <div>
        <h2>Pick from Synology Photos</h2>
        <div class="small muted">Shared Space · Latest photos · Click tiles to select</div>
      </div>
      <button type="button" class="btn btn-ghost btn-sm" data-close-modal>✕</button>
    </div>

    <div class="stack" style="gap:0.85rem;">
      ${
        people.length > 0
          ? `
        <details class="picker-filter-box" id="picker-people-details">
          <summary class="row-between" style="cursor:pointer; list-style:none;">
            <span class="small"><strong>Filter by People</strong> <span id="picker-people-summary" class="muted">(All Shared Space photos)</span></span>
            <span class="small muted">Tap to expand ▾</span>
          </summary>
          <div class="stack" style="margin-top:0.65rem; gap:0.55rem;">
            <div class="person-chip-grid" id="picker-selected-people"></div>
            <div class="people-search-row">
              <input type="search" id="picker-people-search" class="people-search-input" placeholder="Search people by name…" autocomplete="off" />
              <select id="picker-match-mode" style="padding:0.42rem 0.6rem; border-radius:8px; border:1px solid var(--border); background:var(--bg);">
                <option value="or">Any (OR)</option>
                <option value="and">All (AND)</option>
              </select>
              <button type="button" id="picker-clear-people" class="btn btn-sm hidden">Clear Filter</button>
            </div>
            <div class="people-picker-scroll" style="max-height:145px;">
              <div class="person-chip-grid" id="picker-people-chips"></div>
            </div>
          </div>
        </details>`
          : ""
      }

      <div class="row-between small muted">
        <span id="picker-status-text">Loading latest 50 photos…</span>
        <span id="picker-selected-count">0 selected</span>
      </div>

      <div class="picker-scroll-area" id="picker-scroll-area">
        <div class="picker-grid" id="picker-grid"></div>
        <div id="picker-load-more-wrap" style="text-align:center; padding:0.9rem 0 0.2rem;" class="hidden">
          <button type="button" class="btn" id="btn-load-more">Load 50 More</button>
        </div>
      </div>

      <div class="picker-footer stack" style="gap:0.65rem;">
        ${
          targetPanel
            ? `<div class="small muted">Selected photos will be imported to Library and added to <strong>${esc(targetPanel.display_name)}</strong>.</div>`
            : `
          <div class="row-between">
            <label class="checkbox-row small">
              <input type="checkbox" id="picker-add-all" ${manualPanels.length > 0 ? "checked" : ""} />
              <strong>Add imported photos to all active panels (${manualPanels.length})</strong>
            </label>
            <div id="picker-panel-picks" class="row ${manualPanels.length > 0 ? "hidden" : ""}">
              ${manualPanels
                .map(
                  (p) => `
                <label class="checkbox-row small">
                  <input type="checkbox" class="picker-panel-cb" value="${esc(p.id)}" />
                  <span>${esc(p.display_name)}</span>
                </label>
              `
                )
                .join("")}
            </div>
          </div>`
        }
        <div class="row-between">
          <div class="row">
            <button type="button" class="btn btn-sm hidden" id="btn-clear-selection">Clear Selection</button>
          </div>
          <div class="row">
            <button type="button" class="btn" data-close-modal>Cancel</button>
            <button type="button" class="btn btn-primary" id="btn-import-selected" disabled>Import Selected</button>
          </div>
        </div>
      </div>
    </div>
    `,
    { wide: true }
  );

  const gridEl = modal.querySelector("#picker-grid");
  const statusEl = modal.querySelector("#picker-status-text");
  const selCountEl = modal.querySelector("#picker-selected-count");
  const loadMoreWrap = modal.querySelector("#picker-load-more-wrap");
  const loadMoreBtn = modal.querySelector("#btn-load-more");
  const clearSelBtn = modal.querySelector("#btn-clear-selection");
  const importBtn = modal.querySelector("#btn-import-selected");
  const addAllCb = modal.querySelector("#picker-add-all");
  const panelPicks = modal.querySelector("#picker-panel-picks");

  if (addAllCb && panelPicks) {
    addAllCb.addEventListener("change", () => {
      panelPicks.classList.toggle("hidden", addAllCb.checked);
    });
  }

  function syncSelectionUi() {
    const count = selectedItems.size;
    selCountEl.textContent = `${count} selected`;
    clearSelBtn.classList.toggle("hidden", count === 0);
    importBtn.disabled = count === 0;
    importBtn.textContent = count > 0 ? `Import ${count} Photo${count === 1 ? "" : "s"}` : "Import Selected";
  }

  function renderGrid(append = false, newItems = []) {
    const renderCard = (item) => {
      const isSel = selectedItems.has(item.item_id);
      return `
        <div class="picker-tile ${isSel ? "selected" : ""}" data-item-id="${item.item_id}">
          <div class="picker-thumb-wrap">
            <img src="${browseThumbUrl(item)}" alt="${esc(item.filename)}" loading="lazy" />
            <input type="checkbox" class="photo-select-cb" ${isSel ? "checked" : ""} tabindex="-1" />
            ${item.in_library ? `<span class="pill pill-success picker-lib-badge">In Library</span>` : ""}
          </div>
          <div class="picker-tile-meta">
            <div class="photo-title" title="${esc(item.filename)}">${esc(item.filename)}</div>
            <div class="small muted">${esc(formatUnixDate(item.taken_at))}</div>
          </div>
        </div>
      `;
    };

    if (!append) {
      if (loadedItems.length === 0) {
        gridEl.innerHTML = `<div class="muted small" style="grid-column:1/-1; text-align:center; padding:2rem;">No photos found for this filter.</div>`;
      } else {
        gridEl.innerHTML = loadedItems.map(renderCard).join("");
      }
    } else if (newItems.length > 0) {
      gridEl.insertAdjacentHTML("beforeend", newItems.map(renderCard).join(""));
    }

    loadMoreWrap.classList.toggle("hidden", !hasMore);
    loadMoreBtn.disabled = loading;
    loadMoreBtn.textContent = loading ? "Loading…" : "Load 50 More";
    statusEl.textContent = `Showing ${loadedItems.length} photo${loadedItems.length === 1 ? "" : "s"}${
      selectedPeople.size ? ` · filtered by ${selectedPeople.size} person${selectedPeople.size === 1 ? "" : "s"}` : ""
    }`;
  }

  async function fetchPage({ append = false } = {}) {
    const seq = ++requestSeq;
    loading = true;
    if (!append) {
      loadedItems = [];
      nextOffset = 0;
      hasMore = false;
      gridEl.innerHTML = `<div class="muted small" style="grid-column:1/-1; text-align:center; padding:2rem;">Loading photos from Synology…</div>`;
      loadMoreWrap.classList.add("hidden");
    } else {
      loadMoreBtn.disabled = true;
      loadMoreBtn.textContent = "Loading…";
    }

    const qs = new URLSearchParams({
      offset: String(append ? nextOffset : 0),
      limit: "50",
      match_mode: matchMode,
    });
    if (selectedPeople.size > 0) {
      qs.set("person_ids", Array.from(selectedPeople).join(","));
    }

    try {
      const data = await api(`/api/synology/browse?${qs}`);
      if (seq !== requestSeq) return;
      const batch = data.items || [];
      if (append) {
        const seen = new Set(loadedItems.map((i) => i.item_id));
        const fresh = batch.filter((i) => !seen.has(i.item_id));
        loadedItems = loadedItems.concat(fresh);
        nextOffset = data.next_offset ?? nextOffset + batch.length;
        hasMore = Boolean(data.has_more);
        loading = false;
        renderGrid(true, fresh);
      } else {
        loadedItems = batch;
        nextOffset = data.next_offset ?? batch.length;
        hasMore = Boolean(data.has_more);
        loading = false;
        renderGrid(false);
      }
    } catch (err) {
      if (seq !== requestSeq) return;
      loading = false;
      gridEl.innerHTML = `<div class="error-text small" style="grid-column:1/-1; padding:1rem;">${esc(err.message)}</div>`;
      loadMoreWrap.classList.add("hidden");
    }
  }

  // Tile click delegation
  gridEl.addEventListener("click", (e) => {
    const tile = e.target.closest("[data-item-id]");
    if (!tile) return;
    const itemId = Number(tile.dataset.itemId);
    const item = loadedItems.find((i) => i.item_id === itemId);
    if (!item) return;
    const cb = tile.querySelector('input[type="checkbox"]');
    if (selectedItems.has(itemId)) {
      selectedItems.delete(itemId);
      tile.classList.remove("selected");
      if (cb) cb.checked = false;
    } else {
      selectedItems.set(itemId, item);
      tile.classList.add("selected");
      if (cb) cb.checked = true;
    }
    syncSelectionUi();
  });

  loadMoreBtn.addEventListener("click", () => fetchPage({ append: true }));

  clearSelBtn.addEventListener("click", () => {
    selectedItems.clear();
    gridEl.querySelectorAll(".picker-tile.selected").forEach((el) => {
      el.classList.remove("selected");
      const cb = el.querySelector('input[type="checkbox"]');
      if (cb) cb.checked = false;
    });
    syncSelectionUi();
  });

  // Searchable people filter wiring
  if (people.length > 0) {
    const byId = new Map(people.map((p) => [Number(p.person_id), p]));
    const summaryEl = modal.querySelector("#picker-people-summary");
    const selBar = modal.querySelector("#picker-selected-people");
    const chipsEl = modal.querySelector("#picker-people-chips");
    const searchInput = modal.querySelector("#picker-people-search");
    const matchSel = modal.querySelector("#picker-match-mode");
    const clearPeopleBtn = modal.querySelector("#picker-clear-people");

    const chipHtml = (person, isSel, removable = false) => {
      const pid = Number(person.person_id);
      const initial = (person.name || "?").trim().charAt(0).toUpperCase();
      return `
        <button type="button" class="person-chip ${isSel ? "selected" : ""}" data-filter-pid="${pid}">
          <span class="person-avatar">
            <img src="/api/synology/person-thumb/${pid}" alt="" loading="lazy" onerror="this.remove()" />
            <span>${esc(initial)}</span>
          </span>
          <span>${esc(person.name)}</span>
          <span class="small muted">(${person.item_count})</span>
          ${removable ? `<span class="small muted">✕</span>` : ""}
        </button>
      `;
    };

    const renderPeopleFilter = () => {
      const q = (searchInput.value || "").trim().toLowerCase();
      clearPeopleBtn.classList.toggle("hidden", selectedPeople.size === 0 && !q);

      const selList = Array.from(selectedPeople).map((id) => byId.get(id)).filter(Boolean);
      summaryEl.textContent = selList.length
        ? `(${selList.map((p) => p.name).join(", ")})`
        : "(All Shared Space photos)";

      selBar.innerHTML = selList.length
        ? selList.map((p) => chipHtml(p, true, true)).join("")
        : "";

      const matches = q ? people.filter((p) => (p.name || "").toLowerCase().includes(q)) : people;
      chipsEl.innerHTML = matches.length
        ? matches.map((p) => chipHtml(p, selectedPeople.has(Number(p.person_id)), false)).join("")
        : `<span class="small muted">No people matching "${esc(searchInput.value.trim())}".</span>`;
    };

    const toggleFilterPerson = (e) => {
      const btn = e.target.closest("[data-filter-pid]");
      if (!btn) return;
      const pid = Number(btn.dataset.filterPid);
      if (selectedPeople.has(pid)) selectedPeople.delete(pid);
      else selectedPeople.add(pid);
      renderPeopleFilter();
      fetchPage({ append: false });
    };

    selBar.addEventListener("click", toggleFilterPerson);
    chipsEl.addEventListener("click", toggleFilterPerson);
    searchInput.addEventListener("input", renderPeopleFilter);
    matchSel.addEventListener("change", () => {
      matchMode = matchSel.value;
      if (selectedPeople.size > 0) fetchPage({ append: false });
    });
    clearPeopleBtn.addEventListener("click", () => {
      selectedPeople.clear();
      searchInput.value = "";
      renderPeopleFilter();
      fetchPage({ append: false });
    });
    renderPeopleFilter();
  }

  // Import selected photos
  importBtn.addEventListener("click", async () => {
    const itemsToImport = Array.from(selectedItems.values()).map((it) => ({
      item_id: it.item_id,
      filename: it.filename,
      taken_at: it.taken_at || 0,
      thumb_unit_id: it.thumb_unit_id || it.item_id,
      thumb_cache_key: it.thumb_cache_key || "",
    }));
    if (!itemsToImport.length) return;

    importBtn.disabled = true;
    importBtn.textContent = `Importing ${itemsToImport.length}…`;

    let panel_ids = [];
    let add_to_all = false;
    if (targetPanel) {
      panel_ids = [targetPanel.id];
    } else if (addAllCb?.checked) {
      add_to_all = true;
    } else {
      panel_ids = Array.from(modal.querySelectorAll(".picker-panel-cb:checked")).map((el) => el.value);
    }

    try {
      const res = await api("/api/synology/browse/import", {
        method: "POST",
        body: {
          items: itemsToImport,
          panel_ids,
          add_to_all,
          preferred_person_ids: Array.from(selectedPeople),
        },
      });
      const total = res.imported?.length ?? 0;
      const msgParts = [];
      if (res.created_count) msgParts.push(`${res.created_count} imported`);
      if (res.reused_count) msgParts.push(`${res.reused_count} already in library`);
      toast(msgParts.length ? `Synology Photos: ${msgParts.join(", ")}` : `Processed ${total} photo(s)`, "success");
      if (res.errors?.length) {
        toast(`Skipped ${res.errors.length} photo(s): ${res.errors[0].error}`, "error");
      }
      close();
      if (onImported) onImported(res);
    } catch (err) {
      toast(err.message, "error");
      syncSelectionUi();
    }
  });

  // Initial load: latest 50 photos
  fetchPage({ append: false });
}
