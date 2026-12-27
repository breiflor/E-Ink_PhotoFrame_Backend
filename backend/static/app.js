// Main SPA router, auth gate, and header health indicator.

import { api, setUnauthorizedHandler, toast } from "./api.js";
import { renderPanelDetailView, renderPanelsView } from "./panels.js";
import { renderPhotosView } from "./photos.js";
import { renderSettingsView } from "./settings.js";
import { hasPendingShare, renderShareReceiveView } from "./share_target.js";

const root = document.getElementById("app-root");
const loginOverlay = document.getElementById("login-overlay");
const loginForm = document.getElementById("login-form");
const loginError = document.getElementById("login-error");
const logoutBtn = document.getElementById("logout-btn");
const mqttPill = document.getElementById("mqtt-pill");

let authState = { auth_enabled: false, authenticated: true };

function showLogin() {
  loginOverlay.classList.remove("hidden");
  document.getElementById("login-password").focus();
}

function hideLogin() {
  loginOverlay.classList.add("hidden");
  loginError.classList.add("hidden");
}

setUnauthorizedHandler(() => {
  authState.authenticated = false;
  showLogin();
});

async function refreshHealthPill() {
  try {
    const h = await api("/api/health");
    const m = h.mqtt || {};
    mqttPill.className = "pill " + (m.connected ? "pill-success" : m.configured ? "pill-warn" : "pill-muted");
    mqttPill.textContent = m.connected ? "MQTT: Online" : m.configured ? "MQTT: Connecting" : "MQTT: Off";
  } catch {
    mqttPill.className = "pill pill-danger";
    mqttPill.textContent = "Backend Offline";
  }
}

function updateNavActive(routeKey) {
  document.querySelectorAll(".nav-link").forEach((link) => {
    link.classList.toggle("active", link.dataset.route === routeKey);
  });
}

async function route() {
  if (authState.auth_enabled && !authState.authenticated) {
    showLogin();
    return;
  }
  // 1. Query-param share handoff (/?share=receive, /?share=done&ids=..., /?share=sw_missing)
  const searchParams = new URLSearchParams(window.location.search);
  const shareParam = searchParams.get("share");
  if (shareParam) {
    const queryStr = window.location.search.replace(/^\?/, "");
    // Clean URL query params so reload doesn't re-trigger
    window.history.replaceState(null, "", "/#share-receive");
    updateNavActive("photos");
    await renderShareReceiveView(root, queryStr);
    return;
  }

  const rawHash = (window.location.hash || "#panels").replace(/^#\/?/, "");
  const [hashPath, hashQuery = ""] = rawHash.split("?");
  const [section, param] = hashPath.split("/");

  try {
    if (section === "share-receive" || (await hasPendingShare())) {
      updateNavActive("photos");
      await renderShareReceiveView(root, hashQuery);
    } else if (section === "panel" && param) {
      updateNavActive("panels");
      await renderPanelDetailView(root, decodeURIComponent(param));
    } else if (section === "photos") {
      updateNavActive("photos");
      await renderPhotosView(root);
    } else if (section === "settings") {
      updateNavActive("settings");
      await renderSettingsView(root);
    } else {
      updateNavActive("panels");
      await renderPanelsView(root);
    }
  } catch (err) {
    if (err.message !== "Authentication required") {
      toast(err.message, "error");
    }
  }
}

loginForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const pwInput = document.getElementById("login-password");
  loginError.classList.add("hidden");
  try {
    authState = await api("/api/auth/login", {
      method: "POST",
      body: { password: pwInput.value },
    });
    pwInput.value = "";
    logoutBtn.classList.toggle("hidden", !authState.auth_enabled);
    hideLogin();
    route();
  } catch (err) {
    loginError.textContent = err.message;
    loginError.classList.remove("hidden");
  }
});

logoutBtn.addEventListener("click", async () => {
  await api("/api/auth/logout", { method: "POST" });
  authState.authenticated = false;
  showLogin();
});

window.addEventListener("hashchange", route);

async function bootstrap() {
  try {
    authState = await api("/api/auth/status");
    logoutBtn.classList.toggle("hidden", !(authState.auth_enabled && authState.authenticated));
    if (authState.auth_enabled && !authState.authenticated) {
      showLogin();
    } else {
      hideLogin();
      await route();
    }
  } catch (err) {
    root.innerHTML = `<div class="card"><p class="error-text">Unable to reach backend: ${err.message}</p></div>`;
  }
  refreshHealthPill();
  setInterval(refreshHealthPill, 15000);
}

bootstrap();

if ("serviceWorker" in navigator) {
  window.addEventListener("load", () => {
    navigator.serviceWorker
      .register("/sw.js")
      .then((reg) => reg.update().catch(() => {}))
      .catch(() => {});
  });
}
