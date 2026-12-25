// Push notifications (ADR-146). Only shows what the panel's server pushed; it caches nothing and
// never touches the login token. A tap opens the page the message points to, on this same address
// (the server only knows its own local address, the phone reaches it through Tailscale).
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("push", (event) => {
  let msg = {};
  try { msg = event.data ? event.data.json() : {}; } catch { msg = { body: event.data && event.data.text() }; }
  let path = "/";
  try { const u = new URL(msg.url || "/", self.location.origin); path = u.pathname + u.search; } catch { /* keep / */ }
  event.waitUntil(self.registration.showNotification(msg.title || "AI Ops Centre", {
    body: msg.body || "", icon: "/icon-192.png", badge: "/icon-192.png", tag: msg.tag || undefined,
    renotify: Boolean(msg.tag),   // without it a note with a tag that is still listed is swapped silently (ADR-232)
    data: { path },
  }));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const target = new URL((event.notification.data && event.notification.data.path) || "/", self.location.origin).href;
  event.waitUntil((async () => {
    const wins = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    for (const w of wins) {
      if (new URL(w.url).origin === self.location.origin && "navigate" in w) { await w.focus(); return w.navigate(target); }
    }
    return self.clients.openWindow(target);
  })());
});
