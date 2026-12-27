// Photo library, bulk drag-and-drop uploader ("Add to all panels"), and bulk actions.

import { api, esc, openModal, toast } from "./api.js";
import { openCropEditor } from "./cropper.js";
import { openSynologyPickerModal } from "./synology_picker.js";

let previewMode = "eink"; // "eink" | "original"
let filterPanelId = "all";
let searchQuery = "";

export async function renderPhotosView(root) {
  root.innerHTML = `<div class="muted">Loading photo library…</div>`;
  const [photos, panels] = await Promise.all([api("/api/photos"), api("/api/panels")]);
  const activePanels = panels.filter((p) => p.status === "active");
  const panelMap = new Map(panels.map((p) => [p.id, p]));
  const selectedIds = new Set();

  const filtered = photos.filter((p) => {
    if (filterPanelId === "unassigned" && (p.panel_ids || []).length > 0) return false;
    if (filterPanelId !== "all" && filterPanelId !== "unassigned" && !(p.panel_ids || []).includes(filterPanelId)) {
      return false;
    }
    if (searchQuery) {
      const q = searchQuery.toLowerCase();
      return (
        (p.title || "").toLowerCase().includes(q) ||
        (p.original_filename || "").toLowerCase().includes(q)
      );
    }
    return true;
  });

  root.innerHTML = `
    <div class="page-header">
      <div>
        <h1>Photo Library (${photos.length})</h1>
        <p class="muted small" style="margin:0.2rem 0 0;">Upload JPEG, PNG, WebP, or iPhone HEIC photos. Originals are preserved for re-cropping.</p>
      </div>
      <div class="row">
        <button type="button" class="btn btn-primary btn-sm" id="btn-pick-synology-top">☁ Pick from Synology</button>
        <button type="button" class="btn btn-sm ${previewMode === "eink" ? "btn-primary" : ""}" id="toggle-eink">E-Ink Preview</button>
        <button type="button" class="btn btn-sm ${previewMode === "original" ? "btn-primary" : ""}" id="toggle-orig">Originals</button>
      </div>
    </div>

    <div class="card stack" style="margin-bottom:1.2rem;">
      <div class="dropzone" id="upload-dropzone">
        <h3>Drop photos here or tap to choose</h3>
        <p class="muted small" style="margin:0;">Supports bulk uploads from phone or desktop · EXIF orientation handled automatically</p>
        <input type="file" id="upload-input" accept="image/*,.heic,.heif" multiple class="hidden" />
      </div>

      <div class="row-between">
        <div class="row">
          <label class="checkbox-row">
            <input type="checkbox" id="upload-add-all" ${activePanels.length > 0 ? "checked" : ""} />
            <strong>Add uploaded photos to all active panels (${activePanels.length})</strong>
          </label>
          <div id="upload-panel-picks" class="row ${activePanels.length > 0 ? "hidden" : ""}">
            ${activePanels
              .map(
                (p) => `
              <label class="checkbox-row small">
                <input type="checkbox" class="upload-panel-cb" value="${esc(p.id)}" />
                <span>${esc(p.display_name)}</span>
              </label>
            `
              )
              .join("")}
          </div>
        </div>
        <span id="upload-progress" class="small muted"></span>
      </div>
    </div>

    <div class="row-between" style="margin-bottom:0.9rem;">
      <div class="row">
        <input type="text" id="photo-search" placeholder="Search photos…" value="${esc(searchQuery)}" style="padding:0.45rem 0.7rem; border-radius:8px; border:1px solid var(--border); background:var(--surface);" />
        <select id="photo-filter-panel" style="padding:0.45rem 0.7rem; border-radius:8px; border:1px solid var(--border); background:var(--surface);">
          <option value="all" ${filterPanelId === "all" ? "selected" : ""}>All Photos</option>
          <option value="unassigned" ${filterPanelId === "unassigned" ? "selected" : ""}>Not in any Queue</option>
          ${activePanels
            .map(
              (p) => `<option value="${esc(p.id)}" ${filterPanelId === p.id ? "selected" : ""}>In: ${esc(p.display_name)}</option>`
            )
            .join("")}
        </select>
      </div>

      <div id="bulk-bar" class="row hidden">
        <span id="bulk-count" class="small muted"></span>
        <button type="button" class="btn btn-sm btn-primary" id="btn-bulk-assign">Assign to Panel…</button>
        <button type="button" class="btn btn-sm btn-danger" id="btn-bulk-delete">Delete Selected</button>
      </div>
    </div>

    ${
      filtered.length === 0
        ? `<div class="card muted" style="text-align:center; padding:2rem;">No matching photos yet. Drop some images above to get started.</div>`
        : `
      <div class="grid-photos">
        ${filtered
          .map((photo) => {
            const ver = encodeURIComponent(photo.preview_version || "0");
            const imgSrc =
              previewMode === "original"
                ? `/api/photos/${encodeURIComponent(photo.id)}/original`
                : `/api/photos/${encodeURIComponent(photo.id)}/preview?orientation=0&v=${ver}`;
            const badges = (photo.panel_ids || [])
              .map((pid) => panelMap.get(pid))
              .filter(Boolean)
              .map((p) => `<span class="pill pill-muted">${esc(p.display_name)}</span>`)
              .join("");
            return `
            <article class="card photo-card" data-photo-card="${esc(photo.id)}">
              <div class="photo-thumb-wrap" data-open-crop="${esc(photo.id)}">
                <img src="${imgSrc}" alt="${esc(photo.title)}" loading="lazy" />
                <input type="checkbox" class="photo-select-cb" data-select-photo="${esc(photo.id)}" onclick="event.stopPropagation()" />
              </div>
              <div class="photo-title" title="${esc(photo.title)}">${esc(photo.title)}</div>
              <div class="small muted">${photo.width}×${photo.height}${photo.rotation_deg ? ` · ${photo.rotation_deg}°` : ""}</div>
              <div class="badge-list">${badges || `<span class="small muted">Library only</span>`}</div>
              <div class="row-between" style="margin-top:auto;">
                <button type="button" class="btn btn-sm" data-edit-photo="${esc(photo.id)}">Crop / Preview</button>
                <button type="button" class="btn btn-danger btn-sm" data-delete-photo="${esc(photo.id)}">Delete</button>
              </div>
            </article>
          `;
          })
          .join("")}
      </div>`
    }
  `;

  // Preview mode toggle & Synology picker
  root.querySelector("#btn-pick-synology-top")?.addEventListener("click", () => {
    openSynologyPickerModal({
      activePanels,
      onImported: () => renderPhotosView(root),
    });
  });
  root.querySelector("#toggle-eink").onclick = () => {
    previewMode = "eink";
    renderPhotosView(root);
  };
  root.querySelector("#toggle-orig").onclick = () => {
    previewMode = "original";
    renderPhotosView(root);
  };

  // Search & filter
  root.querySelector("#photo-search").addEventListener("input", (e) => {
    searchQuery = e.target.value;
    renderPhotosView(root);
  });
  root.querySelector("#photo-filter-panel").addEventListener("change", (e) => {
    filterPanelId = e.target.value;
    renderPhotosView(root);
  });

  // Upload target toggle
  const addAllCb = root.querySelector("#upload-add-all");
  const panelPicks = root.querySelector("#upload-panel-picks");
  addAllCb.addEventListener("change", () => {
    panelPicks.classList.toggle("hidden", addAllCb.checked);
  });

  // Upload handler
  const dropzone = root.querySelector("#upload-dropzone");
  const fileInput = root.querySelector("#upload-input");
  const progressEl = root.querySelector("#upload-progress");

  async function handleFiles(fileList) {
    const files = Array.from(fileList || []);
    if (!files.length) return;
    const fd = new FormData();
    files.forEach((f) => fd.append("files", f));
    fd.append("add_to_all", addAllCb.checked ? "true" : "false");
    if (!addAllCb.checked) {
      const ids = Array.from(root.querySelectorAll(".upload-panel-cb:checked")).map((el) => el.value);
      fd.append("panel_ids", JSON.stringify(ids));
    }
    progressEl.textContent = `Uploading & dithering ${files.length} photo(s)…`;
    try {
      const res = await api("/api/photos/upload", { method: "POST", body: fd });
      if (res.uploaded.length) {
        toast(`Uploaded ${res.uploaded.length} photo(s)`, "success");
      }
      if (res.errors?.length) {
        toast(`Skipped ${res.errors.length} file(s): ${res.errors[0].error}`, "error");
      }
      renderPhotosView(root);
    } catch (err) {
      progressEl.textContent = "";
      toast(err.message, "error");
    }
  }

  dropzone.addEventListener("click", () => fileInput.click());
  fileInput.addEventListener("change", (e) => handleFiles(e.target.files));
  dropzone.addEventListener("dragover", (e) => {
    e.preventDefault();
    dropzone.classList.add("dragover");
  });
  dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
  dropzone.addEventListener("drop", (e) => {
    e.preventDefault();
    dropzone.classList.remove("dragover");
    handleFiles(e.dataTransfer.files);
  });

  // Bulk selection
  const bulkBar = root.querySelector("#bulk-bar");
  const bulkCount = root.querySelector("#bulk-count");
  const syncBulkUi = () => {
    bulkBar.classList.toggle("hidden", selectedIds.size === 0);
    bulkCount.textContent = `${selectedIds.size} selected`;
  };

  root.querySelectorAll("[data-select-photo]").forEach((cb) => {
    cb.addEventListener("change", () => {
      const pid = cb.dataset.selectPhoto;
      const card = cb.closest(".photo-card");
      if (cb.checked) {
        selectedIds.add(pid);
        card?.classList.add("selected");
      } else {
        selectedIds.delete(pid);
        card?.classList.remove("selected");
      }
      syncBulkUi();
    });
  });

  root.querySelector("#btn-bulk-assign")?.addEventListener("click", () => {
    openAssignModal(Array.from(selectedIds), activePanels, () => renderPhotosView(root));
  });

  root.querySelector("#btn-bulk-delete")?.addEventListener("click", async () => {
    if (!confirm(`Permanently delete ${selectedIds.size} selected photo(s)?`)) return;
    try {
      for (const pid of selectedIds) {
        await api(`/api/photos/${encodeURIComponent(pid)}`, { method: "DELETE" });
      }
      toast(`Deleted ${selectedIds.size} photo(s)`);
      renderPhotosView(root);
    } catch (err) {
      toast(err.message, "error");
    }
  });

  // Per-card actions
  root.querySelectorAll("[data-edit-photo], [data-open-crop]").forEach((el) => {
    el.addEventListener("click", () => {
      const pid = el.dataset.editPhoto || el.dataset.openCrop;
      openCropEditor(pid, { onSaved: () => renderPhotosView(root) });
    });
  });

  root.querySelectorAll("[data-delete-photo]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (!confirm("Delete this photo from library and all panel queues?")) return;
      try {
        await api(`/api/photos/${encodeURIComponent(btn.dataset.deletePhoto)}`, { method: "DELETE" });
        toast("Photo deleted");
        renderPhotosView(root);
      } catch (err) {
        toast(err.message, "error");
      }
    });
  });
}

function openAssignModal(photoIds, activePanels, onDone) {
  const { modal, close } = openModal(`
    <div class="modal-header">
      <h2>Assign ${photoIds.length} Photo(s) to Panels</h2>
      <button type="button" class="btn btn-ghost btn-sm" data-close-modal>✕</button>
    </div>
    ${
      activePanels.length === 0
        ? `<p class="muted">No active panels available yet.</p>`
        : `
      <form id="assign-form" class="stack">
        ${activePanels
          .map(
            (p) => `
          <label class="checkbox-row">
            <input type="checkbox" name="panel_id" value="${esc(p.id)}" />
            <span><strong>${esc(p.display_name)}</strong> <span class="mono small muted">(${esc(p.name)})</span></span>
          </label>
        `
          )
          .join("")}
        <div class="row-between" style="margin-top:0.5rem;">
          <button type="button" class="btn btn-sm" id="btn-select-all-panels">Select All</button>
          <div class="row">
            <button type="button" class="btn" data-close-modal>Cancel</button>
            <button type="submit" class="btn btn-primary">Add to Queues</button>
          </div>
        </div>
      </form>`
    }
  `);

  modal.querySelector("#btn-select-all-panels")?.addEventListener("click", () => {
    modal.querySelectorAll('input[name="panel_id"]').forEach((cb) => {
      cb.checked = true;
    });
  });

  modal.querySelector("#assign-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const chosen = Array.from(modal.querySelectorAll('input[name="panel_id"]:checked')).map((el) => el.value);
    if (!chosen.length) {
      toast("Select at least one panel", "error");
      return;
    }
    try {
      for (const panelId of chosen) {
        await api(`/api/panels/${encodeURIComponent(panelId)}/queue`, {
          method: "POST",
          body: { photo_ids: photoIds },
        });
      }
      toast(`Added to ${chosen.length} panel queue(s)`, "success");
      close();
      onDone();
    } catch (err) {
      toast(err.message, "error");
    }
  });
}
