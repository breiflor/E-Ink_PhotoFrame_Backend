// Lightweight PWA Service Worker for Android Chrome "Install app" + Web Share Target.
// Never caches /api/* requests so photo previews, uploads, and auth stay live.

const SHELL_CACHE = "eink-photoframe-shell-v5";
const SHARE_DB_NAME = "eink-share-db";
const SHARE_STORE_NAME = "pending_shares";

const SHELL_ASSETS = [
  "/",
  "/manifest.webmanifest",
  "/static/styles.css",
  "/static/app.js",
  "/static/api.js",
  "/static/panels.js",
  "/static/photos.js",
  "/static/cropper.js",
  "/static/synology_picker.js",
  "/static/share_target.js",
  "/static/settings.js",
  "/static/favicon.svg",
  "/static/icons/icon-192.png",
];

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

async function stashSharedFiles(files) {
  const db = await openShareDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(SHARE_STORE_NAME, "readwrite");
    tx.objectStore(SHARE_STORE_NAME).put({
      id: "latest",
      createdAt: Date.now(),
      files,
    });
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

async function handleShareTargetPost(request) {
  try {
    const formData = await request.formData();
    // Collect any shared File/Blob entries (primarily under "files", plus any fallback key)
    const validFiles = [];
    for (const val of formData.values()) {
      if (val && typeof val === "object" && typeof val.size === "number" && val.size > 0 && typeof val.arrayBuffer === "function") {
        validFiles.push(val);
      }
    }
    if (validFiles.length > 0) {
      await stashSharedFiles(validFiles);
      return Response.redirect(new URL("/?share=receive", self.location.origin).href, 303);
    }
    return Response.redirect(new URL("/?share=empty", self.location.origin).href, 303);
  } catch {
    return Response.redirect(new URL("/?share=error", self.location.origin).href, 303);
  }
}

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(SHELL_CACHE)
      .then((cache) =>
        Promise.all(
          SHELL_ASSETS.map(async (asset) => {
            try {
              const res = await fetch(new Request(asset, { cache: "reload" }));
              if (res.ok) await cache.put(asset, res);
            } catch {
              // Ignore individual asset precache failures while offline
            }
          })
        )
      )
      .catch(() => {})
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== SHELL_CACHE).map((k) => caches.delete(k)))
    )
  );
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // Handle Android PWA Web Share Target POST -> stash in IndexedDB -> redirect GET with query param
  if (req.method === "POST" && url.pathname === "/share-target") {
    event.respondWith(handleShareTargetPost(req));
    return;
  }

  if (req.method !== "GET") return;
  // Never intercept or cache API endpoints
  if (url.pathname.startsWith("/api/")) return;

  // Network-first with ETag revalidation for shell/static assets, falling back to cache only when offline
  const isShellAsset = url.pathname === "/" || url.pathname.startsWith("/static/");
  const networkFetch = url.pathname.startsWith("/static/")
    ? fetch(new Request(req.url, { cache: "no-cache", credentials: "same-origin" }))
    : fetch(req);

  event.respondWith(
    networkFetch
      .then((res) => {
        if (res.ok && isShellAsset) {
          const copy = res.clone();
          caches.open(SHELL_CACHE).then((cache) => cache.put(url.pathname, copy)).catch(() => {});
        }
        return res;
      })
      .catch(() => caches.match(req).then((hit) => hit || caches.match(url.pathname)))
  );
});
