// Interactive landscape/portrait crop & rotate editor with live 7-color E-Ink dither preview.

import { api, esc, openModal, toast } from "./api.js";

const ASPECT_LANDSCAPE = 800 / 480; // 5:3
const ASPECT_PORTRAIT = 480 / 800;  // 3:5

function clamp(v, min, max) {
  return Math.max(min, Math.min(max, v));
}

function defaultCropForAspect(imgW, imgH, targetAspect) {
  const imgAspect = imgW / imgH;
  if (imgAspect > targetAspect) {
    const w = targetAspect / imgAspect;
    return { x: (1 - w) / 2, y: 0, w, h: 1 };
  }
  const h = imgAspect / targetAspect;
  return { x: 0, y: (1 - h) / 2, w: 1, h };
}

export async function openCropEditor(photoId, { initialMode = "landscape", onSaved = null } = {}) {
  const photo = await api(`/api/photos/${encodeURIComponent(photoId)}`);
  let mode = initialMode === "portrait" ? "portrait" : "landscape";
  let rotation = photo.rotation_deg || 0;
  let cropLandscape = photo.crop_landscape ? { ...photo.crop_landscape } : null;
  let cropPortrait = photo.crop_portrait ? { ...photo.crop_portrait } : null;
  let title = photo.title || photo.original_filename;
  let gamma = Number(photo.gamma ?? 1.0);
  let brightness = Number(photo.brightness ?? 1.0);
  let contrast = Number(photo.contrast ?? 1.0);
  let saturation = Number(photo.saturation ?? 1.0);

  const { modal, close } = openModal(
    `
    <div class="modal-header">
      <h2>Edit Photo &amp; E-Ink Preview</h2>
      <button type="button" class="btn btn-ghost btn-sm" data-close-modal>✕</button>
    </div>
    <div class="stack">
      <div class="row-between">
        <label class="field" style="flex:1; min-width:200px;">
          <span>Photo Title</span>
          <input type="text" id="crop-title" value="${esc(title)}" maxlength="200" />
        </label>
        <div class="row" style="margin-top:1.1rem;">
          <button type="button" id="mode-landscape" class="btn btn-sm">Landscape (800×480)</button>
          <button type="button" id="mode-portrait" class="btn btn-sm">Portrait (480×800)</button>
          <button type="button" id="btn-rotate" class="btn btn-sm">↻ Rotate 90°</button>
          <button type="button" id="btn-reset-crop" class="btn btn-sm">Center Crop</button>
        </div>
      </div>

      <div class="cropper-layout">
        <div>
          <div class="row-between small muted" style="margin-bottom:0.35rem;">
            <span>Drag crop frame or corner handles</span>
            <span id="crop-rot-label">Rotation: ${rotation}°</span>
          </div>
          <div class="crop-stage-wrap">
            <div class="crop-stage" id="crop-stage">
              <canvas id="crop-source-canvas"></canvas>
              <div class="crop-box hidden" id="crop-box">
                <div class="crop-grid"></div>
                <div class="crop-handle nw" data-handle="nw"></div>
                <div class="crop-handle ne" data-handle="ne"></div>
                <div class="crop-handle sw" data-handle="sw"></div>
                <div class="crop-handle se" data-handle="se"></div>
              </div>
            </div>
          </div>
        </div>

        <div class="eink-preview-box">
          <div class="row-between small muted" style="margin-bottom:0.5rem;">
            <strong>Live 7-Color E-Ink Preview</strong>
            <span id="preview-status">Rendering…</span>
          </div>
          <img id="eink-live-img" alt="7-Color E-Ink Preview" />
          <p class="small muted" style="margin:0.5rem 0 0;">
            Calibrated ACeP Floyd-Steinberg dither as sent to your frame.
          </p>

          <div class="tone-sliders">
            <div class="row-between" style="margin-bottom:0.45rem;">
              <strong class="small">Tone &amp; Brightness (this photo)</strong>
              <div class="row" style="gap:0.35rem;">
                <button type="button" id="btn-lift-dark" class="btn btn-sm">☀ Lift Dark Photo</button>
                <button type="button" id="btn-reset-tone" class="btn btn-sm">Reset</button>
              </div>
            </div>
            <label class="slider-row">
              <span>Shadows / Gamma</span>
              <input type="range" id="sl-gamma" min="0.5" max="2.0" step="0.05" value="${gamma.toFixed(2)}" />
              <span class="mono small" id="val-gamma">${gamma.toFixed(2)}</span>
            </label>
            <label class="slider-row">
              <span>Brightness</span>
              <input type="range" id="sl-brightness" min="0.5" max="2.0" step="0.05" value="${brightness.toFixed(2)}" />
              <span class="mono small" id="val-brightness">${brightness.toFixed(2)}</span>
            </label>
            <label class="slider-row">
              <span>Contrast</span>
              <input type="range" id="sl-contrast" min="0.5" max="2.0" step="0.05" value="${contrast.toFixed(2)}" />
              <span class="mono small" id="val-contrast">${contrast.toFixed(2)}</span>
            </label>
            <label class="slider-row">
              <span>Saturation</span>
              <input type="range" id="sl-saturation" min="0.0" max="2.2" step="0.05" value="${saturation.toFixed(2)}" />
              <span class="mono small" id="val-saturation">${saturation.toFixed(2)}</span>
            </label>
          </div>
        </div>
      </div>

      <div class="row-between">
        <span class="small muted">Crops are saved separately for landscape and portrait panels.</span>
        <div class="row">
          <button type="button" class="btn" data-close-modal>Cancel</button>
          <button type="button" id="btn-save-crop" class="btn btn-primary">Save Changes</button>
        </div>
      </div>
    </div>
    `,
    { wide: true }
  );

  const canvas = modal.querySelector("#crop-source-canvas");
  const ctx = canvas.getContext("2d");
  const cropBoxEl = modal.querySelector("#crop-box");
  const previewImg = modal.querySelector("#eink-live-img");
  const previewStatus = modal.querySelector("#preview-status");
  const rotLabel = modal.querySelector("#crop-rot-label");
  const titleInput = modal.querySelector("#crop-title");
  const btnLand = modal.querySelector("#mode-landscape");
  const btnPort = modal.querySelector("#mode-portrait");

  const srcImg = new Image();
  srcImg.crossOrigin = "same-origin";

  let displayW = 1;
  let displayH = 1;
  let previewTimer = null;
  let previewSeq = 0;

  function activeAspect() {
    return mode === "portrait" ? ASPECT_PORTRAIT : ASPECT_LANDSCAPE;
  }

  function getActiveCrop() {
    const existing = mode === "portrait" ? cropPortrait : cropLandscape;
    if (existing) return existing;
    return defaultCropForAspect(displayW, displayH, activeAspect());
  }

  function setActiveCrop(box) {
    if (mode === "portrait") {
      cropPortrait = box;
    } else {
      cropLandscape = box;
    }
  }

  function drawRotatedSource() {
    if (!srcImg.naturalWidth) return;
    const swap = rotation % 180 !== 0;
    const rw = swap ? srcImg.naturalHeight : srcImg.naturalWidth;
    const rh = swap ? srcImg.naturalWidth : srcImg.naturalHeight;

    // Fit nicely inside editor viewport (max 520x420)
    const scale = Math.min(520 / rw, 420 / rh, 1);
    displayW = Math.max(40, Math.round(rw * scale));
    displayH = Math.max(40, Math.round(rh * scale));
    canvas.width = displayW;
    canvas.height = displayH;
    canvas.style.width = `${displayW}px`;
    canvas.style.height = `${displayH}px`;

    ctx.save();
    ctx.clearRect(0, 0, displayW, displayH);
    ctx.translate(displayW / 2, displayH / 2);
    ctx.rotate((rotation * Math.PI) / 180);
    const drawW = swap ? displayH : displayW;
    const drawH = swap ? displayW : displayH;
    ctx.drawImage(srcImg, -drawW / 2, -drawH / 2, drawW, drawH);
    ctx.restore();

    rotLabel.textContent = `Rotation: ${rotation}°`;
    btnLand.classList.toggle("btn-primary", mode === "landscape");
    btnPort.classList.toggle("btn-primary", mode === "portrait");
    renderCropBox();
    schedulePreview();
  }

  function renderCropBox() {
    const box = getActiveCrop();
    cropBoxEl.classList.remove("hidden");
    cropBoxEl.style.left = `${box.x * displayW}px`;
    cropBoxEl.style.top = `${box.y * displayH}px`;
    cropBoxEl.style.width = `${box.w * displayW}px`;
    cropBoxEl.style.height = `${box.h * displayH}px`;
  }

  function schedulePreview(immediate = false) {
    clearTimeout(previewTimer);
    const run = async () => {
      const seq = ++previewSeq;
      previewStatus.textContent = "Rendering…";
      const orientation = mode === "portrait" ? 90 : 0;
      const box = mode === "portrait" ? cropPortrait : cropLandscape;
      const qs = new URLSearchParams({
        orientation: String(orientation),
        rotation_deg: String(rotation),
        gamma: gamma.toFixed(2),
        brightness: brightness.toFixed(2),
        contrast: contrast.toFixed(2),
        saturation: saturation.toFixed(2),
      });
      if (box) qs.set("crop", JSON.stringify(box));
      try {
        const res = await fetch(`/api/photos/${encodeURIComponent(photoId)}/preview?${qs}`, {
          credentials: "same-origin",
        });
        if (!res.ok) throw new Error("Preview failed");
        const blob = await res.blob();
        if (seq !== previewSeq) return;
        const oldUrl = previewImg.dataset.blobUrl;
        const nextUrl = URL.createObjectURL(blob);
        previewImg.src = nextUrl;
        previewImg.dataset.blobUrl = nextUrl;
        if (oldUrl) URL.revokeObjectURL(oldUrl);
        previewStatus.textContent = mode === "portrait" ? "480×800" : "800×480";
      } catch {
        if (seq === previewSeq) previewStatus.textContent = "Preview error";
      }
    };
    if (immediate) run();
    else previewTimer = setTimeout(run, 180);
  }

  // Pointer drag / resize handling
  let dragState = null;

  cropBoxEl.addEventListener("pointerdown", (e) => {
    e.preventDefault();
    const handle = e.target.dataset?.handle || "move";
    const startBox = { ...getActiveCrop() };
    dragState = {
      handle,
      startX: e.clientX,
      startY: e.clientY,
      startBox,
      pxBox: {
        x: startBox.x * displayW,
        y: startBox.y * displayH,
        w: startBox.w * displayW,
        h: startBox.h * displayH,
      },
    };
    cropBoxEl.setPointerCapture(e.pointerId);
  });

  cropBoxEl.addEventListener("pointermove", (e) => {
    if (!dragState) return;
    const dx = e.clientX - dragState.startX;
    const dy = e.clientY - dragState.startY;
    const aspect = activeAspect();
    let { x, y, w, h } = dragState.pxBox;
    const minW = Math.min(48, displayW * 0.2);

    if (dragState.handle === "move") {
      x = clamp(x + dx, 0, displayW - w);
      y = clamp(y + dy, 0, displayH - h);
    } else {
      // Anchor opposite corner and lock aspect ratio
      const right = x + w;
      const bottom = y + h;
      if (dragState.handle === "se") {
        let newW = clamp(w + dx, minW, displayW - x);
        let newH = newW / aspect;
        if (y + newH > displayH) {
          newH = displayH - y;
          newW = newH * aspect;
        }
        w = newW;
        h = newH;
      } else if (dragState.handle === "sw") {
        let newW = clamp(w - dx, minW, right);
        let newH = newW / aspect;
        if (y + newH > displayH) {
          newH = displayH - y;
          newW = newH * aspect;
        }
        x = right - newW;
        w = newW;
        h = newH;
      } else if (dragState.handle === "ne") {
        let newW = clamp(w + dx, minW, displayW - x);
        let newH = newW / aspect;
        if (bottom - newH < 0) {
          newH = bottom;
          newW = newH * aspect;
        }
        y = bottom - newH;
        w = newW;
        h = newH;
      } else if (dragState.handle === "nw") {
        let newW = clamp(w - dx, minW, right);
        let newH = newW / aspect;
        if (bottom - newH < 0) {
          newH = bottom;
          newW = newH * aspect;
        }
        x = right - newW;
        y = bottom - newH;
        w = newW;
        h = newH;
      }
    }

    setActiveCrop({
      x: Number((x / displayW).toFixed(5)),
      y: Number((y / displayH).toFixed(5)),
      w: Number((w / displayW).toFixed(5)),
      h: Number((h / displayH).toFixed(5)),
    });
    renderCropBox();
    schedulePreview();
  });

  cropBoxEl.addEventListener("pointerup", () => {
    dragState = null;
  });

  btnLand.onclick = () => {
    mode = "landscape";
    drawRotatedSource();
  };
  btnPort.onclick = () => {
    mode = "portrait";
    drawRotatedSource();
  };
  modal.querySelector("#btn-rotate").onclick = () => {
    rotation = (rotation + 90) % 360;
    // Reset manual crops when rotating so boxes remain aspect-valid
    cropLandscape = null;
    cropPortrait = null;
    drawRotatedSource();
  };
  modal.querySelector("#btn-reset-crop").onclick = () => {
    if (mode === "portrait") cropPortrait = null;
    else cropLandscape = null;
    renderCropBox();
    schedulePreview(true);
  };

  const slGamma = modal.querySelector("#sl-gamma");
  const slBrightness = modal.querySelector("#sl-brightness");
  const slContrast = modal.querySelector("#sl-contrast");
  const slSaturation = modal.querySelector("#sl-saturation");

  const syncSlidersUi = () => {
    slGamma.value = gamma.toFixed(2);
    slBrightness.value = brightness.toFixed(2);
    slContrast.value = contrast.toFixed(2);
    slSaturation.value = saturation.toFixed(2);
    modal.querySelector("#val-gamma").textContent = gamma.toFixed(2);
    modal.querySelector("#val-brightness").textContent = brightness.toFixed(2);
    modal.querySelector("#val-contrast").textContent = contrast.toFixed(2);
    modal.querySelector("#val-saturation").textContent = saturation.toFixed(2);
  };

  slGamma.addEventListener("input", () => {
    gamma = Number(slGamma.value);
    syncSlidersUi();
    schedulePreview();
  });
  slBrightness.addEventListener("input", () => {
    brightness = Number(slBrightness.value);
    syncSlidersUi();
    schedulePreview();
  });
  slContrast.addEventListener("input", () => {
    contrast = Number(slContrast.value);
    syncSlidersUi();
    schedulePreview();
  });
  slSaturation.addEventListener("input", () => {
    saturation = Number(slSaturation.value);
    syncSlidersUi();
    schedulePreview();
  });

  modal.querySelector("#btn-lift-dark").onclick = () => {
    gamma = 1.35;
    brightness = 1.1;
    contrast = 1.05;
    saturation = 1.15;
    syncSlidersUi();
    schedulePreview(true);
  };
  modal.querySelector("#btn-reset-tone").onclick = () => {
    gamma = 1.0;
    brightness = 1.0;
    contrast = 1.0;
    saturation = 1.0;
    syncSlidersUi();
    schedulePreview(true);
  };

  modal.querySelector("#btn-save-crop").onclick = async () => {
    const saveBtn = modal.querySelector("#btn-save-crop");
    saveBtn.disabled = true;
    try {
      const payload = {
        title: titleInput.value.trim() || photo.title,
        rotation_deg: rotation,
        crop_landscape: cropLandscape,
        clear_crop_landscape: cropLandscape === null,
        crop_portrait: cropPortrait,
        clear_crop_portrait: cropPortrait === null,
        gamma,
        brightness,
        contrast,
        saturation,
      };
      const updated = await api(`/api/photos/${encodeURIComponent(photoId)}`, {
        method: "PATCH",
        body: payload,
      });
      toast("Photo settings saved", "success");
      close();
      if (onSaved) onSaved(updated);
    } catch (err) {
      toast(err.message, "error");
      saveBtn.disabled = false;
    }
  };

  srcImg.onload = () => drawRotatedSource();
  srcImg.onerror = () => toast("Failed to load original image", "error");
  srcImg.src = `/api/photos/${encodeURIComponent(photoId)}/original`;
}
