// comm-radar service worker: chỉ lưu đệm vỏ app (CSS/JS/icon/trang offline). KHÔNG lưu trang có dữ liệu việc/tin nhắn.
const CACHE = "comm-radar-v3";
const SHELL = ["/static/style.css", "/static/app.js", "/static/offline.html", "/static/icons/icon-192.png",
  "/static/icons/favicon-32.png"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys()
    .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", (e) => {
  const req = e.request;
  const url = new URL(req.url);
  if (req.method !== "GET" || url.origin !== location.origin) return;
  if (req.mode === "navigate") {
    // trang luôn lấy mới từ máy chủ; mất mạng → trang offline
    e.respondWith(fetch(req).catch(() => caches.match("/static/offline.html")));
    return;
  }
  if (url.pathname.startsWith("/static/")) {
    // vỏ app: trả bản đệm ngay, đồng thời cập nhật nền
    e.respondWith(caches.open(CACHE).then(async (c) => {
      const hit = await c.match(req);
      const net = fetch(req).then((r) => { if (r.ok) c.put(req, r.clone()); return r; }).catch(() => hit);
      return hit || net;
    }));
  }
});
