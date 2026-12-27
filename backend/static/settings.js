// Global settings: timezone, calibrated 7-color E-Ink palette, MQTT status, and Synology Photos connection.

import { api, esc, formatRelative, formatTime, toast } from "./api.js";

const COLOR_ORDER = ["black", "white", "green", "blue", "red", "yellow", "orange"];
const COMMON_TIMEZONES = [
  "UTC",
  "Europe/Berlin",
  "Europe/Zurich",
  "Europe/Vienna",
  "Europe/London",
  "Europe/Paris",
  "America/New_York",
  "America/Chicago",
  "America/Los_Angeles",
  "Asia/Tokyo",
];

function rgbToHex([r, g, b]) {
  return (
    "#" +
    [r, g, b]
      .map((n) => Math.max(0, Math.min(255, Number(n) || 0)).toString(16).padStart(2, "0"))
      .join("")
  );
}

function hexToRgb(hex) {
  const clean = hex.replace("#", "");
  return [
    parseInt(clean.slice(0, 2), 16) || 0,
    parseInt(clean.slice(2, 4), 16) || 0,
    parseInt(clean.slice(4, 6), 16) || 0,
  ];
}

export async function renderSettingsView(root) {
  root.innerHTML = `<div class="muted">Loading settings…</div>`;
  const [data, panels] = await Promise.all([api("/api/settings"), api("/api/panels")]);
  const mqtt = data.mqtt || {};
  const syno = data.synology || {};
  const adj = data.image_adjustments || { brightness: 1.0, contrast: 1.0, saturation: 1.0, gamma: 1.0 };
  const shareCfg = data.share_target || { mode: "all_manual", panel_ids: [] };
  const activePanels = panels.filter((p) => p.status === "active");
  const shareSelectedIds = new Set(shareCfg.panel_ids || []);
  const synoConnected = Boolean(syno.connected);
  const synoExpired = syno.status === "expired";

  root.innerHTML = `
    <div class="page-header">
      <div>
        <h1>Settings</h1>
        <p class="muted small" style="margin:0.2rem 0 0;">Synology Photos connection, Quiet Hours timezone, calibrated 7-color ACeP palette, and MQTT diagnostics.</p>
      </div>
    </div>

    <div class="stack">
      <div class="card stack" id="synology-settings-card">
        <div class="row-between">
          <div>
            <h3 style="margin:0 0 0.25rem;">Synology Photos (Shared Space)</h3>
            <p class="small muted" style="margin:0;">
              Connect directly to your local NAS DSM URL to sync the latest family photos by recognized people. Only the DSM session token is stored (0600); passwords are never saved.
            </p>
          </div>
          <span class="pill ${synoConnected ? "pill-success" : synoExpired ? "pill-warn" : "pill-muted"}">
            ${synoConnected ? "Connected" : synoExpired ? "Session Expired" : "Not Connected"}
          </span>
        </div>

        ${
          synoExpired
            ? `<div class="alert-warn small">
                <strong>Your Synology DSM session expired.</strong> Panels are continuing to shuffle their locally cached family photos. Sign in below to resume daily syncs.
              </div>`
            : ""
        }

        ${
          synoConnected
            ? `
          <div class="form-grid" style="background:var(--bg); padding:0.85rem; border-radius:8px; border:1px solid var(--border);">
            <div><div class="small muted">NAS Address</div><div class="mono small">${esc(syno.nas_url)}</div></div>
            <div><div class="small muted">Account / Space</div><div class="small"><strong>${esc(syno.account)}</strong> · Shared Space</div></div>
            <div><div class="small muted">Last Sync</div><div class="small" title="${esc(formatTime(syno.last_sync_at))}">${esc(formatRelative(syno.last_sync_at))}</div></div>
            <div><div class="small muted">TLS Verification</div><div class="small">${syno.verify_tls ? "Strict TLS" : "Ignoring LAN cert mismatch"}</div></div>
          </div>
          ${syno.last_sync_error ? `<div class="error-text small">${esc(syno.last_sync_error)}</div>` : ""}

          <form id="syno-schedule-form" class="row-between">
            <div class="row">
              <label class="field">
                <span>Daily Auto-Sync Time</span>
                <input type="time" name="synology_sync_time" value="${esc(syno.sync_time || "03:00")}" required />
              </label>
              <button type="submit" class="btn btn-sm" style="margin-top:1.15rem;">Save Sync Time</button>
            </div>
            <div class="row" style="margin-top:1.15rem;">
              <button type="button" class="btn btn-primary btn-sm" id="btn-syno-sync-all">Sync All Feeds Now</button>
              <button type="button" class="btn btn-danger btn-sm" id="btn-syno-logout">Disconnect</button>
            </div>
          </form>
        `
            : `
          <form id="syno-login-form" class="stack">
            <div class="form-grid">
              <label class="field">
                <span>Local / DSM NAS URL *</span>
                <input type="text" name="nas_url" placeholder="http://192.168.1.10:5000" value="${esc(syno.nas_url || "")}" required />
              </label>
              <label class="field">
                <span>DSM Account *</span>
                <input type="text" name="account" placeholder="username" value="${esc(syno.account || "")}" autocomplete="username" required />
              </label>
              <label class="field">
                <span>Password *</span>
                <input type="password" name="password" autocomplete="current-password" required />
              </label>
              <label class="field">
                <span>2FA One-Time Code (optional)</span>
                <input type="text" name="otp" placeholder="6-digit OTP" inputmode="numeric" autocomplete="one-time-code" />
              </label>
            </div>
            <div class="row-between">
              <label class="checkbox-row small">
                <input type="checkbox" name="ignore_tls" ${syno.verify_tls === false ? "checked" : ""} />
                <span>Ignore TLS certificate / hostname mismatch (for self-signed LAN IP HTTPS)</span>
              </label>
              <button type="submit" class="btn btn-primary" id="btn-syno-login">Connect to Synology Photos</button>
            </div>
          </form>
        `
        }
      </div>

      <div class="card">
        <div class="row-between">
          <div>
            <h3 style="margin:0 0 0.25rem;">MQTT Broker Connection</h3>
            <div class="small muted">
              ${
                mqtt.configured
                  ? `Broker <span class="mono">${esc(mqtt.broker)}:${esc(mqtt.port)}</span> (TLS: ${mqtt.tls ? "on" : "off"})`
                  : "Not configured (add <span class='mono'>config/mqtt_config1.cfg</span> or <span class='mono'>MQTT_BROKER</span> env var)."
              }
            </div>
            ${mqtt.last_error ? `<div class="error-text small" style="margin-top:0.35rem;">${esc(mqtt.last_error)}</div>` : ""}
          </div>
          <span class="pill ${mqtt.connected ? "pill-success" : mqtt.configured ? "pill-warn" : "pill-muted"}">
            ${mqtt.connected ? "Connected" : mqtt.configured ? "Reconnecting…" : "Disabled"}
          </span>
        </div>
        <p class="small muted" style="margin:0.75rem 0 0;">
          Listening on wildcard topics <span class="mono">Eink_frame/+/get_image</span>, <span class="mono">Eink_frame/+/ack</span>, and <span class="mono">Eink_frame/+/reset</span>.
        </p>
      </div>

      <form id="share-target-form" class="card stack">
        <div>
          <h3 style="margin:0 0 0.25rem;">Android Share Target ("Share With PhotoFrame")</h3>
          <p class="small muted" style="margin:0;">
            When you share 1 or more photos to the installed PhotoFrame app from Android Gallery, Camera, or WhatsApp, they upload instantly to this default target.
          </p>
        </div>

        <div class="form-grid" style="max-width:420px;">
          <label class="field">
            <span>Default Target for Shared Photos</span>
            <select name="share_mode" id="share-mode-select">
              <option value="all_manual" ${shareCfg.mode === "all_manual" ? "selected" : ""}>All active manual-queue panels (Default)</option>
              <option value="selected" ${shareCfg.mode === "selected" ? "selected" : ""}>Specific selected panels</option>
              <option value="library_only" ${shareCfg.mode === "library_only" ? "selected" : ""}>Photo Library only (no panel queue)</option>
            </select>
          </label>
        </div>

        <div id="share-panels-box" class="row ${shareCfg.mode === "selected" ? "" : "hidden"}">
          ${
            activePanels.length
              ? activePanels
                  .map(
                    (p) => `
                  <label class="checkbox-row small">
                    <input type="checkbox" name="share_panel_id" value="${esc(p.id)}" ${shareSelectedIds.has(p.id) ? "checked" : ""} />
                    <span>${esc(p.display_name)} <span class="mono muted">(${esc(p.name)})</span></span>
                  </label>
                `
                  )
                  .join("")
              : `<span class="small muted">No active panels configured yet.</span>`
          }
        </div>

        <div class="row-between">
          <span class="small muted">Tip: if "PhotoFrame" doesn't show in Android's Share sheet yet, uninstall &amp; reinstall the app in Chrome.</span>
          <button type="submit" class="btn btn-primary">Save Share Default</button>
        </div>
      </form>

      <form id="tz-form" class="card stack">
        <h3 style="margin:0;">Schedule Timezone (Quiet Hours &amp; Daily Sync)</h3>
        <div class="row">
          <label class="field" style="min-width:260px;">
            <span>IANA Timezone</span>
            <input type="text" name="timezone" list="tz-suggestions" value="${esc(data.timezone)}" required />
            <datalist id="tz-suggestions">
              ${COMMON_TIMEZONES.map((tz) => `<option value="${esc(tz)}"></option>`).join("")}
            </datalist>
          </label>
          <button type="submit" class="btn btn-primary" style="margin-top:1.15rem;">Save Timezone</button>
        </div>
      </form>

      <form id="adj-form" class="card stack">
        <div class="row-between">
          <div>
            <h3 style="margin:0;">Global E-Ink Image Tuning (All Panels &amp; Synology Feeds)</h3>
            <p class="small muted" style="margin:0.2rem 0 0;">Leave at 1.00 if bright photos already look good, and use the per-photo sliders in the Crop Editor for dark shots. Increase Gamma (&gt;1.0) to gently lift shadows globally.</p>
          </div>
          <button type="button" class="btn btn-sm" id="btn-reset-adj">Reset to 1.00</button>
        </div>

        <div class="form-grid">
          <label class="slider-row">
            <span>Shadows / Gamma</span>
            <input type="range" name="gamma" min="0.5" max="2.0" step="0.05" value="${Number(adj.gamma ?? 1).toFixed(2)}" data-out="g-gamma" />
            <span class="mono small" id="g-gamma">${Number(adj.gamma ?? 1).toFixed(2)}</span>
          </label>
          <label class="slider-row">
            <span>Brightness</span>
            <input type="range" name="brightness" min="0.5" max="2.0" step="0.05" value="${Number(adj.brightness ?? 1).toFixed(2)}" data-out="g-brightness" />
            <span class="mono small" id="g-brightness">${Number(adj.brightness ?? 1).toFixed(2)}</span>
          </label>
          <label class="slider-row">
            <span>Contrast</span>
            <input type="range" name="contrast" min="0.5" max="2.0" step="0.05" value="${Number(adj.contrast ?? 1).toFixed(2)}" data-out="g-contrast" />
            <span class="mono small" id="g-contrast">${Number(adj.contrast ?? 1).toFixed(2)}</span>
          </label>
          <label class="slider-row">
            <span>Saturation</span>
            <input type="range" name="saturation" min="0.0" max="2.2" step="0.05" value="${Number(adj.saturation ?? 1).toFixed(2)}" data-out="g-saturation" />
            <span class="mono small" id="g-saturation">${Number(adj.saturation ?? 1).toFixed(2)}</span>
          </label>
        </div>

        <div class="row-between">
          <span class="small muted">Saving clears the render cache so panels pick up the new tuning on next wake-up.</span>
          <button type="submit" class="btn btn-primary">Save Image Tuning</button>
        </div>
      </form>

      <form id="palette-form" class="card stack">
        <div class="row-between">
          <div>
            <h3 style="margin:0;">Calibrated 7-Color E-Ink Palette</h3>
            <p class="small muted" style="margin:0.2rem 0 0;">Preserves the hardware-calibrated GxEPD2_730c color values. Saving clears cached renders.</p>
          </div>
          <button type="button" class="btn btn-sm" id="btn-reset-palette">Reset to Calibrated Defaults</button>
        </div>

        <div class="palette-grid">
          ${COLOR_ORDER.map((name, idx) => {
            const rgb = data.palette_rgb[name] || [0, 0, 0];
            return `
              <label class="palette-item">
                <input type="color" name="color_${name}" value="${rgbToHex(rgb)}" />
                <div>
                  <strong style="text-transform:capitalize;">${idx}: ${name}</strong>
                  <div class="small muted mono">${rgb.join(", ")}</div>
                </div>
              </label>
            `;
          }).join("")}
        </div>

        <div class="row-between">
          <span class="small muted">Indices 0–6 map directly to the ESP32 4bpp nibble protocol.</span>
          <button type="submit" class="btn btn-primary">Save Palette</button>
        </div>
      </form>
    </div>
  `;

  // Synology login handler
  root.querySelector("#syno-login-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = root.querySelector("#btn-syno-login");
    btn.disabled = true;
    btn.textContent = "Connecting…";
    const fd = new FormData(e.target);
    try {
      const res = await api("/api/synology/login", {
        method: "POST",
        body: {
          nas_url: String(fd.get("nas_url") || "").trim(),
          account: String(fd.get("account") || "").trim(),
          password: String(fd.get("password") || ""),
          otp: String(fd.get("otp") || "").trim(),
          verify_tls: fd.get("ignore_tls") !== "on",
        },
      });
      toast(`Connected to Synology Photos (${res.people_count ?? 0} people found)`, "success");
      renderSettingsView(root);
    } catch (err) {
      toast(err.message, "error");
      btn.disabled = false;
      btn.textContent = "Connect to Synology Photos";
    }
  });

  // Synology daily sync time
  root.querySelector("#syno-schedule-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      await api("/api/settings", {
        method: "PATCH",
        body: { synology_sync_time: String(fd.get("synology_sync_time") || "03:00") },
      });
      toast("Daily Synology sync time updated", "success");
      renderSettingsView(root);
    } catch (err) {
      toast(err.message, "error");
    }
  });

  // Sync all Synology feeds now
  root.querySelector("#btn-syno-sync-all")?.addEventListener("click", async (e) => {
    const btn = e.target;
    btn.disabled = true;
    btn.textContent = "Syncing…";
    try {
      const res = await api("/api/synology/sync", { method: "POST" });
      if (res.error) toast(res.error, "error");
      else toast(`Synced ${res.panels?.length ?? 0} Synology panel feed(s)`, "success");
      renderSettingsView(root);
    } catch (err) {
      toast(err.message, "error");
      btn.disabled = false;
      btn.textContent = "Sync All Feeds Now";
    }
  });

  // Disconnect Synology
  root.querySelector("#btn-syno-logout")?.addEventListener("click", async () => {
    if (!confirm("Disconnect Synology Photos? Cached family photos will stay on disk until cleared.")) return;
    await api("/api/synology/logout", { method: "POST" });
    toast("Disconnected from Synology Photos");
    renderSettingsView(root);
  });

  // Android Share Target settings
  const shareModeSel = root.querySelector("#share-mode-select");
  const sharePanelsBox = root.querySelector("#share-panels-box");
  shareModeSel?.addEventListener("change", () => {
    sharePanelsBox?.classList.toggle("hidden", shareModeSel.value !== "selected");
  });

  root.querySelector("#share-target-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const mode = shareModeSel.value;
    const panel_ids =
      mode === "selected"
        ? Array.from(root.querySelectorAll('input[name="share_panel_id"]:checked')).map((el) => el.value)
        : [];
    try {
      await api("/api/settings", {
        method: "PATCH",
        body: { share_target: { mode, panel_ids } },
      });
      toast("Android Share Target default saved", "success");
      renderSettingsView(root);
    } catch (err) {
      toast(err.message, "error");
    }
  });

  root.querySelector("#tz-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      await api("/api/settings", {
        method: "PATCH",
        body: { timezone: String(fd.get("timezone") || "UTC").trim() },
      });
      toast("Timezone updated", "success");
      renderSettingsView(root);
    } catch (err) {
      toast(err.message, "error");
    }
  });

  // Global image tuning sliders
  root.querySelectorAll('#adj-form input[type="range"]').forEach((sl) => {
    sl.addEventListener("input", () => {
      const out = root.querySelector(`#${sl.dataset.out}`);
      if (out) out.textContent = Number(sl.value).toFixed(2);
    });
  });

  root.querySelector("#adj-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      await api("/api/settings", {
        method: "PATCH",
        body: {
          image_adjustments: {
            gamma: Number(fd.get("gamma") || 1.0),
            brightness: Number(fd.get("brightness") || 1.0),
            contrast: Number(fd.get("contrast") || 1.0),
            saturation: Number(fd.get("saturation") || 1.0),
          },
        },
      });
      toast("Global E-Ink image tuning saved", "success");
      renderSettingsView(root);
    } catch (err) {
      toast(err.message, "error");
    }
  });

  root.querySelector("#btn-reset-adj").addEventListener("click", async () => {
    try {
      await api("/api/settings", { method: "PATCH", body: { reset_image_adjustments: true } });
      toast("Global image tuning reset to 1.00", "success");
      renderSettingsView(root);
    } catch (err) {
      toast(err.message, "error");
    }
  });

  root.querySelector("#palette-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const palette_rgb = {};
    COLOR_ORDER.forEach((name) => {
      palette_rgb[name] = hexToRgb(String(fd.get(`color_${name}`) || "#000000"));
    });
    try {
      await api("/api/settings", { method: "PATCH", body: { palette_rgb } });
      toast("Palette updated and render cache refreshed", "success");
      renderSettingsView(root);
    } catch (err) {
      toast(err.message, "error");
    }
  });

  root.querySelector("#btn-reset-palette").addEventListener("click", async () => {
    try {
      await api("/api/settings", { method: "PATCH", body: { reset_palette: true } });
      toast("Palette restored to calibrated defaults", "success");
      renderSettingsView(root);
    } catch (err) {
      toast(err.message, "error");
    }
  });
}
