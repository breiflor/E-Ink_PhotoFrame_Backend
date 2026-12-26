// Global settings: timezone, calibrated 7-color E-Ink palette, MQTT status, Phase 2 Synology preview.

import { api, esc, toast } from "./api.js";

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
  const data = await api("/api/settings");
  const mqtt = data.mqtt || {};

  root.innerHTML = `
    <div class="page-header">
      <div>
        <h1>Settings</h1>
        <p class="muted small" style="margin:0.2rem 0 0;">Global schedule timezone, calibrated 7-color ACeP palette, and broker diagnostics.</p>
      </div>
    </div>

    <div class="stack">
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

      <form id="tz-form" class="card stack">
        <h3 style="margin:0;">Schedule Timezone (Quiet Hours)</h3>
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

      <div class="card">
        <div class="row-between">
          <div>
            <h3 style="margin:0 0 0.25rem;">Synology Photos Integration (Phase 2)</h3>
            <p class="small muted" style="margin:0;">
              Planned next: sign into your Synology NAS (<span class="mono">SYNO.API.Auth</span> + <span class="mono">SYNO.Foto</span> / <span class="mono">SYNO.FotoTeam</span>) to feed the latest family photos by selected people as a dedicated queue mode per panel.
            </p>
          </div>
          <span class="pill pill-accent">Planned</span>
        </div>
      </div>
    </div>
  `;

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
