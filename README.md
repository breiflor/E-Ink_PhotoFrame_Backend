# E-Ink PhotoFrame Backend (v2)

Self-hosted FastAPI + SQLite backend, Web UI, and MQTT image server for 7-color ACeP ESP32 E-Ink photo frames (`800×480`, `GxEPD2_730c`).

## Features
- **Zero firmware changes required:** Uses the existing MQTT protocol (`Eink_frame/<name>/{get_image,ack,reset,send_image}`, 8×48,000 uppercase hex chunks + part 9 config JSON).
- **Responsive Web UI (`:8081`):**
  - Bulk drag-and-drop photo uploads from phone or desktop (JPEG, PNG, WebP, iPhone HEIC with EXIF auto-orientation) OR browse & pick directly from **Synology Photos** (latest 50 + Load 50 more + searchable people filter) with a one-click **"Add to all active panels"** option.
  - Preserves original photos and provides an interactive **Crop, Rotate & Tone Editor** (separate Landscape `800×480` and Portrait `480×800` crop boxes + Shadows/Gamma, Brightness, Contrast, Saturation sliders) with **live 7-color E-Ink Floyd-Steinberg dither preview**.
  - Per-panel **Manual Queue** with drag-to-reorder, playback modes (`In Order`, `Shuffle`, `Newest First`), **Show Next**, and **Pin** overrides.
  - Per-panel settings: refresh interval, **Quiet Hours** (server computes overnight sleep duration to save battery), display orientation (`0°/90°/180°/270°`), and fit mode (`Center Crop` vs. `Letterbox`).
  - **Auto-discovery** of newly powered-on MQTT panels (surfaced as *Pending* in the dashboard) plus manual panel creation and live transfer logs.
  - Optional single-password Web UI authentication via `ADMIN_PASSWORD`.
- **Fast C-speed image pipeline:** Powered by Pillow + `pillow-heif` + vectorized NumPy nibble packing using the hardware-calibrated 7-color ACeP palette.
- **Synology Photos Family Feeds (Shared Space):**
  - Connect directly to your local NAS DSM URL (`SYNO.FotoTeam.*`, session-token-only `0600` storage with 2FA/OTP support and optional LAN TLS mismatch toggle).
  - Select recognized family members (`Any (OR)` / `All (AND)`), orientation filter, and burst duplicate filtering.
  - Daily automatic sync + eager thumbnail caching keeps panels shuffling even if the DSM session expires.
  - **Face-safe full-FOV framing:** never zooms into faces; slides the maximum crop window with headroom and auto-letterboxes individual photos when faces span wider/taller than the frame.
  - Local **Hide/Exclude** per panel and one-click **Save to Library** to promote favorite Synology shots to your static frames' queues.

## Quick Start (Docker Compose on Synology NAS)

1. Copy [config/mqtt_config1.cfg.example](config/mqtt_config1.cfg.example) to `config/mqtt_config1.cfg` and set your Mosquitto credentials.
2. Ensure `mosquitto/config/passwd` and TLS certificates in `mosquitto/certs/` are configured (same as v1).
3. Start the stack:
   ```sh
   docker compose up -d --build
   ```
4. Open the Web UI at `http://<nas-ip>:8081`.

### Environment Variables
| Variable | Default | Description |
| --- | --- | --- |
| `TZ` | `Europe/Berlin` | Timezone used for Quiet Hours calculations |
| `ADMIN_PASSWORD` | *(empty)* | Set to enable cookie-based Web UI login; leave empty for open LAN/VPN access |
| `PORT` | `8081` | HTTP port for Web UI and REST API |
| `DATA_DIR` | `/app/data` | Persistent storage for `photoframe.db`, `originals/`, and `cache/` |
| `CONFIG_DIR` | `/app/config` | Directory containing `mqtt_config1.cfg` |
| `MQTT_BROKER` / `MQTT_PORT` / `MQTT_TLS` / `MQTT_USER` / `MQTT_PASSWORD` | *(from `mqtt_config1.cfg`)* | Optional environment overrides for MQTT broker connection |

Existing v1 panel JSON files mounted at `./eink_panel_storage` are automatically imported on first startup.

## Install as an App on Android (Chrome PWA)
The Web UI ships with a Web App Manifest (`/manifest.webmanifest`), PNG app icons (`192×192`, `512×512`), and a lightweight Service Worker (`/sw.js`).

Chrome on Android requires **trusted HTTPS** to show the standalone **"Install app"** option (plain `http://<nas-ip>:8081` only offers a regular browser shortcut). On your Synology NAS you can enable trusted HTTPS in under a minute using your existing Let's Encrypt certificate:
1. Open **DSM → Control Panel → Login Portal → Advanced → Reverse Proxy → Create**.
2. Set **Source** to `HTTPS`, hostname `bsave.synology.me` (or a subdomain), and port e.g. `8443`; set **Destination** to `HTTP`, hostname `localhost`, port `8081`.
3. Open `https://bsave.synology.me:8443` in Chrome on Android and tap **⋮ → Install app**. *(Tip: if exposing via HTTPS, set `ADMIN_PASSWORD` in `docker-compose.yml`.)*

Once installed, **PhotoFrame** also appears in Android's native **Share** sheet (**Web Share Target**): select one or more photos in Gallery, Camera, or WhatsApp → **Share → PhotoFrame** to upload them immediately to your default panel queue (configurable under **Settings → Android Share Target**). *(If you already installed the app earlier, uninstall & re-install it in Chrome to pick up the updated Share Target manifest immediately.)*

## Running Tests Locally
```sh
pip install -r requirements.txt pytest httpx
./run_tests.sh
```
