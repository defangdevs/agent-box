// Service worker for the web chat app. Its scope is the app's own directory.
//
// It keeps the app usable offline: the page is fetched from the network and
// the last good copy is served when the box cannot be reached, so the owner
// can still open the app and queue a message (the page's outbox sends it
// later). API calls always go to the network. A tap on a notification opens
// or focuses the app.
"use strict";
var CACHE = "agent-box-chat-v1";

// Install primes the cache with the app shell, so an app installed from its
// first visit also opens offline: that visit navigated before this worker
// existed, so no fetch below ever saw it. API calls stay network-only.
self.addEventListener("install", function (event) {
  event.waitUntil(caches.open(CACHE).then(function (cache) {
    return cache.add(new Request(self.registration.scope, {credentials: "same-origin"}));
  }).catch(function () { /* offline or signed out now: the first online visit fills it */ })
    .then(function () { return self.skipWaiting(); }));
});
self.addEventListener("activate", function (event) {
  event.waitUntil(caches.keys().then(function (keys) {
    return Promise.all(keys.filter(function (k) { return k !== CACHE; }).map(function (k) {
      return caches.delete(k);
    }));
  }).then(function () { return self.clients.claim(); }));
});

self.addEventListener("fetch", function (event) {
  var request = event.request;
  // Only the app shell is ever cached. An attachment opened from a thumbnail
  // (api/media/...) is also a navigation, so the URL is checked, not just the
  // mode; every other API call bypasses the worker too.
  if (request.method !== "GET" || request.mode !== "navigate") return;
  if (request.url.split("#")[0] !== self.registration.scope) return;
  event.respondWith(fetch(request).then(function (response) {
    if (response.ok) {
      var copy = response.clone();
      caches.open(CACHE).then(function (cache) { return cache.put(request, copy); })
        .catch(function () { /* a full or missing cache only loses the offline copy */ });
    }
    return response;
  }, function () {
    return caches.match(request).then(function (cached) {
      return cached || new Response("Offline", {status: 503, headers: {"Content-Type": "text/plain"}});
    });
  }));
});

self.addEventListener("push", function (event) {
  var data = {};
  try { data = event.data ? event.data.json() : {}; } catch (e) { data = {}; }
  event.waitUntil(self.registration.showNotification(data.title || "Agent Box", {
    body: data.body || "New answer",
    tag: data.tag || undefined,
    data: {url: self.registration.scope},
  }));
});

self.addEventListener("notificationclick", function (event) {
  event.notification.close();
  var url = (event.notification.data && event.notification.data.url) || self.registration.scope;
  event.waitUntil(self.clients.matchAll({type: "window", includeUncontrolled: true}).then(function (list) {
    for (var i = 0; i < list.length; i++) {
      if (list[i].url.indexOf(self.registration.scope) === 0 && "focus" in list[i]) return list[i].focus();
    }
    return self.clients.openWindow(url);
  }));
});
