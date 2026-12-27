// Android PWA Web Share Target receiver:
// Handles both SW IndexedDB handoff (/?share=receive or pending stash) and direct
// server-fallback upload confirmation (/?share=done&ids=...).

import { api, esc, toast } from "./api.js";
import { openCropEditor } from "./cropper.js";

const SHARE_DB_NAME = "eink-share-db";
const SHARE_STORE_NAME = "pending_shares";

function openShareDb() {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(SHARE_DB_NAME, 1);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(SHARE_STORE_NAME)) {
        db.createObjectStore(SHARE_STORE_NAME, { keyPath: "id" });
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

async function readPendingShare() {
  const db = await openShareDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(SHARE_STORE_NAME, "readonly");
    const req = tx.objectStore(SHARE_STORE_NAME).get("latest");
    req.onsuccess = () => {
      db.close();
      resolve(req.result || null);
    };
    req.onerror = () => {
      db.close();
      reject(req.error);
    };
  });
}

export async function hasPendingShare() {
  try {
    const rec = await readPendingShare();
    return Boolean(rec?.files?.length);
  } catch {
    return false;
  }
}

async function clearPendingShare() {
  const db = await openShareDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(SHARE_STORE_NAME, "readwrite");
    tx.objectStore(SHARE_STORE_NAME).delete("latest");
    tx.oncomplete = () => {
      db.close();
      resolve();
    };
    tx.onerror = () => {
      db.close();
      reject(tx.error);
    };
  });
}

function resolveTargetPanels(shareCfg, panels) {
  const active = panels.filter((p) => p.status === "active");
  const mode = shareCfg?.mode || "all_manual";
  if (mode === "library_only") return [];
  if (mode === "selected") {
    const allowed = new Set(shareCfg?.panel_ids || []);
    return active.filter((p) => allowed.has(p.id));
  }
  return active.filter((p) => p.source_type === "manual");
}

function renderUploadedConfirmation(root, uploaded, targetPanels, errors) {
  const targetSummary = targetPanels.length
    ? `Added to ${targetPanels.map((p) => `<strong>${esc(p.display_name)}</strong>`).join(", ")}`
    : "Saved to your Photo Library";

  root.innerHTML = `
    <div class="page-header">
      <div>
        <h1>Uploaded ${uploaded.length} Shared Photo${uploaded.length === 1 ? "" : "s"}!</h1>
        <p class="muted small" style="margin:0.2rem 0 0;">${targetSummary}. Tweak crop or shadow lift below if needed.</p>
      </div>
      <div class="row">
        <a href="#photos" class="btn btn-primary">Open Photo Library</a>
        <a href="#panels" class="btn">View Panels</a>
      </div>
    </div>

    ${
      errors.length
        ? `<div class="alert-warn small" style="margin-bottom:1rem;">
            Skipped ${errors.length} file(s): ${esc(errors.map((e) => `${e.filename}: ${e.error}`).join("; "))}
          </div>`
        : ""
    }

    <div class="grid-photos" id="shared-uploaded-grid">
      ${uploaded
        .map(
          (photo) => `
        <article class="card photo-card" data-shared-photo="${esc(photo.id)}">
          <div class="photo-thumb-wrap" data-crop-shared="${esc(photo.id)}">
            <img src="/api/photos/${encodeURIComponent(photo.id)}/preview?orientation=0&v=${encodeURIComponent(photo.preview_version || "0")}" alt="${esc(photo.title)}" />
          </div>
          <div class="photo-title" title="${esc(photo.title)}">${esc(photo.title)}</div>
          <div class="small muted">${photo.width}×${photo.height}</div>
          <div class="row-between" style="margin-top:auto;">
            <button type="button" class="btn btn-primary btn-sm btn-block" data-crop-shared="${esc(photo.id)}">Crop &amp; Tone</button>
          </div>
        </article>
      `
        )
        .join("")}
    </div>
  `;

  root.querySelectorAll("[data-crop-shared]").forEach((el) => {
    el.addEventListener("click", () => {
      const pid = el.dataset.cropShared;
      openCropEditor(pid, {
        onSaved: (updated) => {
          const idx = uploaded.findIndex((p) => p.id === updated.id);
          if (idx >= 0) uploaded[idx] = updated;
          renderUploadedConfirmation(root, uploaded, targetPanels, errors);
        },
      });
    });
  });
}

export async function renderShareReceiveView(root, queryStr = "") {
  const qs = new URLSearchParams(queryStr);
  const shareState = qs.get("share") || "";

  // Direct server-side fallback completed upload -> load uploaded photo cards
  if (shareState === "done") {
    const ids = (qs.get("ids") || "").split(",").map((s) => s.trim()).filter(Boolean);
    if (ids.length > 0) {
      root.innerHTML = `<div class="muted">Loading uploaded photo(s)…</div>`;
      try {
        const [photos, panels, settings] = await Promise.all([
          Promise.all(ids.map((id) => api(`/api/photos/${encodeURIComponent(id)}`).catch(() => null))),
          api("/api/panels"),
          api("/api/settings"),
        ]);
        const valid = photos.filter(Boolean);
        const targetPanels = resolveTargetPanels(settings.share_target, panels);
        if (valid.length > 0) {
          toast(`Uploaded ${valid.length} shared photo(s)`, "success");
          renderUploadedConfirmation(root, valid, targetPanels, []);
          return;
        }
      } catch (err) {
        if (err.message === "Authentication required") return;
      }
    }
  }

  if (shareState === "sw_missing" || qs.get("sw") === "missing") {
    root.innerHTML = `
      <div class="card stack" style="max-width:520px; margin:1.5rem auto;">
        <h2 style="margin:0;">App Ready — Share Once More</h2>
        <p class="small muted" style="margin:0;">
          The PhotoFrame service worker just finished activating. Go back to your photo and tap <strong>Share → PhotoFrame</strong> again.
        </p>
        <div class="row"><a href="#photos" class="btn btn-primary">Go to Photo Library</a></div>
      </div>
    `;
    return;
  }

  let record;
  try {
    record = await readPendingShare();
  } catch {
    record = null;
  }

  const files = record?.files || [];
  if (!files.length) {
    root.innerHTML = `
      <div class="card stack" style="max-width:520px; margin:1.5rem auto;">
        <h2 style="margin:0;">No Shared Photos Pending</h2>
        <p class="small muted" style="margin:0;">
          ${
            shareState === "empty" || shareState === "error"
              ? "Android did not attach a supported image file to that share intent."
              : "Share one or more photos from Gallery, Camera, or WhatsApp to upload them straight to your frames."
          }
        </p>
        <div class="row"><a href="#photos" class="btn btn-primary">Open Photo Library</a></div>
      </div>
    `;
    return;
  }

  async function doUpload() {
    root.innerHTML = `
      <div class="card stack" style="max-width:520px; margin:1.5rem auto; text-align:center; padding:2rem 1.5rem;">
        <h2 style="margin:0;">Uploading ${files.length} Shared Photo${files.length === 1 ? "" : "s"}…</h2>
        <p class="small muted" style="margin:0;">Preparing calibrated 7-color E-Ink preview(s) and adding to your frame queue.</p>
      </div>
    `;

    try {
      const [settings, panels] = await Promise.all([api("/api/settings"), api("/api/panels")]);
      const targetPanels = resolveTargetPanels(settings.share_target, panels);

      const fd = new FormData();
      files.forEach((f, idx) => {
        const name = f.name || `shared_photo_${idx + 1}.jpg`;
        fd.append("files", f, name);
      });
      fd.append("add_to_all", "false");
      fd.append("panel_ids", JSON.stringify(targetPanels.map((p) => p.id)));

      const res = await api("/api/photos/upload", { method: "POST", body: fd });
      await clearPendingShare().catch(() => {});

      const uploaded = res.uploaded || [];
      const errors = res.errors || [];
      if (uploaded.length) {
        toast(`Uploaded ${uploaded.length} shared photo(s)`, "success");
        renderUploadedConfirmation(root, uploaded, targetPanels, errors);
      } else {
        toast(errors[0]?.error || "Could not upload shared file(s)", "error");
        root.innerHTML = `
          <div class="card stack" style="max-width:520px; margin:1.5rem auto;">
            <h2 style="margin:0;">Upload Skipped</h2>
            <p class="error-text small">${esc(errors[0]?.error || "Unsupported or empty image file.")}</p>
            <div class="row"><a href="#photos" class="btn btn-primary">Open Photo Library</a></div>
          </div>
        `;
      }
    } catch (err) {
      if (err.message === "Authentication required") return;
      root.innerHTML = `
        <div class="card stack" style="max-width:520px; margin:1.5rem auto;">
          <h2 style="margin:0;">Upload Failed</h2>
          <p class="error-text small">${esc(err.message)}</p>
          <p class="small muted" style="margin:0;">Your ${files.length} shared photo(s) are still waiting safely on this device.</p>
          <div class="row">
            <button type="button" class="btn btn-primary" id="btn-retry-share">Retry Upload</button>
            <button type="button" class="btn btn-danger" id="btn-discard-share">Discard</button>
          </div>
        </div>
      `;
      root.querySelector("#btn-retry-share")?.addEventListener("click", doUpload);
      root.querySelector("#btn-discard-share")?.addEventListener("click", async () => {
        await clearPendingShare().catch(() => {});
        window.location.hash = "#photos";
      });
    }
  }

  await doUpload();
}
