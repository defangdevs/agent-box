(function () {
  "use strict";
  // Server-driven folds (a sign-in wizard) may close again when their state
  // settles. Only folds the operator opened themselves survive a morph whose
  // incoming HTML renders them closed.
  var manuallyOpenFolds = new WeakSet();
  var initializedEditors = new WeakSet();
  function syncEditors() {
    document.querySelectorAll("[data-toggle]").forEach(function (button) {
      var id = button.getAttribute("data-toggle");
      var editor = document.getElementById(id);
      if (!editor) { return; }
      // The server leaves forms visible without JS. Initialize each new
      // editor once, including one inserted when an unavailable list recovers.
      if (!initializedEditors.has(editor)) {
        editor.hidden = true;
        initializedEditors.add(editor);
      }
      button.setAttribute("aria-controls", id);
      button.setAttribute("aria-expanded", String(!editor.hidden));
    });
  }
  function refreshEditorProfiles(editor, incoming) {
    var current = editor.querySelector("select[name=profile]");
    var choices = incoming.querySelector("select[name=profile]");
    if (!current || !choices || current.innerHTML === choices.innerHTML) { return; }
    var selected = current.value;
    current.innerHTML = choices.innerHTML;
    current.value = selected;
    if (current.selectedIndex < 0) { current.value = ""; }
  }
  // Patch the live DOM toward a freshly-rendered document, one region at a
  // time. Rendering stays entirely server-side; this only decides how the
  // new HTML replaces the old.
  //
  // It MORPHS rather than replaces. The old `to.replaceWith(newNode)` threw
  // away every piece of state the server does not render — focus, the caret,
  // scroll position, which rows were folded open — and each one had to be
  // scraped off the doomed subtree and reapplied afterwards, keyed by hand
  // (issue #410 was the second such rescue, for a sign-in code being pasted
  // while #connect-list swapped underneath it). Idiomorph walks the two trees
  // and touches only what actually differs, so an untouched input is never
  // re-created and keeps all of that natively.
  //
  // Nothing here is a live-DOM read of the incoming document: `doc` is an
  // inert DOMParser document, so its iframes never load and its scripts never
  // run.
  function applyDoc(doc, ids) {
    ids.forEach(function (id) {
      var from = doc.getElementById(id);
      var to = document.getElementById(id);
      if (!from || !to) { return; }
      window.Idiomorph.morph(to, from, {
        // The focused element's VALUE is the operator's, not the server's:
        // #connect-list can re-render at any point while a sign-in flow
        // waits, and the rendered (empty) input must not overwrite a
        // half-typed code (issue #410). restoreFocus is on by default and puts
        // focus and selection back if the focused node does have to be
        // replaced.
        ignoreActiveValue: true,
        // NOTE: these belong under `callbacks`, not beside the options above.
        // Idiomorph reads them from there and silently ignores a hook left at
        // the top level — the fold below then closes under the operator with
        // nothing to show for it.
        callbacks: {
          // Keep creation drafts and visibility, while updating the profile
          // choices that another settings action may have added or removed.
          beforeNodeMorphed: function (from, to) {
            // A half-typed draft (the WhatsApp number) is the operator's,
            // not the server's: the profile-star form is posted by fetch and
            // its response morphs #connect-list (issue #1161).
            if (from.nodeType === 1 && from.matches("input[data-draft]")) {
              return false;
            }
            // The pairing QR is drawn by the browser from data-qr, so the
            // server's copy of the box is empty. Redraw only when the payload
            // moved, and never morph the drawing away (issue #1161).
            if (from.nodeType === 1 && from.matches(".conn-qr")) {
              if (to.getAttribute && from.getAttribute("data-qr") !== to.getAttribute("data-qr")) {
                from.setAttribute("data-qr", to.getAttribute("data-qr") || "");
                drawQr(from);
              }
              return false;
            }
            if (from.nodeType === 1 && from.matches("#watch-editor, #email-editor")) {
              refreshEditorProfiles(from, to);
              return false;
            }
          },
          // Which rows the operator folded open is state this HTML does not
          // carry: <details open> is reflected to the attribute when they
          // click it, and the server re-renders a row it is not driving as
          // closed. A faithful morph would therefore close it under them.
          //
          // Only the REMOVAL is vetoed, though. The server does drive this
          // attribute in one direction: a connection card renders itself
          // `open` while its sign-in flow is waiting, starting, exchanging or
          // failed (settings-daemon.py, conn_row), which is how the code the
          // operator has to paste comes into view. Vetoing an ADD as well
          // would leave that wizard collapsed with the code inside it.
          beforeAttributeUpdated: function (name, node, type) {
            if (name === "open" && type === "remove"
                && node.matches("details[data-fold]")
                && manuallyOpenFolds.has(node)) {
              return false;
            }
          }
        }
      });
    });
    syncEditors();
    drawQrs();
  }
  // Draw the WhatsApp pairing QR into each .conn-qr box from its data-qr
  // payload with the vendored encoder. Plain SVG attributes, no style, so the
  // page's content security policy needs nothing extra. Always dark on white
  // with a four-module quiet zone, whatever the page theme.
  function drawQr(box) {
    var payload = box.getAttribute("data-qr");
    box.textContent = "";
    if (!payload || typeof window.qrcode !== "function") { return; }
    var qr;
    try {
      qr = window.qrcode(0, "L");
      qr.addData(payload);
      qr.make();
    } catch (e) { return; }
    var n = qr.getModuleCount(), size = n + 8, d = "";
    for (var r = 0; r < n; r++) {
      for (var c = 0; c < n; c++) {
        if (qr.isDark(r, c)) { d += "M" + (c + 4) + " " + (r + 4) + "h1v1h-1z"; }
      }
    }
    var ns = "http://www.w3.org/2000/svg";
    var svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 " + size + " " + size);
    svg.setAttribute("width", "240");
    svg.setAttribute("height", "240");
    svg.setAttribute("shape-rendering", "crispEdges");
    var bg = document.createElementNS(ns, "rect");
    bg.setAttribute("width", size);
    bg.setAttribute("height", size);
    bg.setAttribute("fill", "#fff");
    var path = document.createElementNS(ns, "path");
    path.setAttribute("d", d);
    path.setAttribute("fill", "#000");
    svg.appendChild(bg);
    svg.appendChild(path);
    box.appendChild(svg);
  }
  function drawQrs() {
    document.querySelectorAll(".conn-qr[data-qr]").forEach(function (box) {
      if (!box.firstChild) { drawQr(box); }
    });
  }
  function parseHTML(text) {
    return new DOMParser().parseFromString(text, "text/html");
  }
  // A background refresh must not erase an action banner the operator has not
  // dismissed. It may replace it with newer feedback when the fetched page
  // actually carries one.
  function applyRefreshDoc(doc, ids) {
    var regions = ids.slice();
    if (doc.querySelector("#msg-slot .msg")) { regions.unshift("msg-slot"); }
    applyDoc(doc, regions);
  }

  document.addEventListener("click", function (e) {
    var summary = e.target.closest("summary");
    if (!summary || e.target.closest("a,button,input,select,textarea,form")) { return; }
    var fold = summary.parentElement;
    if (!fold || !fold.matches("details[data-fold]")) { return; }
    if (fold.open) { manuallyOpenFolds.delete(fold); }
    else { manuallyOpenFolds.add(fold); }
  });

  // Heading links remain ordinary fragment links; copy their absolute URL
  // as a convenience for sharing a direct route to a settings section.
  document.addEventListener("click", function (e) {
    var link = e.target.closest("a.heading-anchor");
    if (!link || !navigator.clipboard || !navigator.clipboard.writeText) { return; }
    var original = link.title;
    navigator.clipboard.writeText(link.href).then(function () {
      link.title = "Link copied";
      window.setTimeout(function () { link.title = original; }, 1500);
    }).catch(function () {});
  });

  // Shared writer for the Danger-zone progress spans (#restart-status,
  // #update-status): set the data-state colour + text, optionally
  // appending a trailing link.
  function setStatus(el, state, text, linkText, href) {
    if (!el) { return; }
    el.setAttribute("data-state", state);
    el.textContent = text;
    if (linkText && href) {
      var link = document.createElement("a");
      link.href = href;
      link.textContent = linkText;
      link.rel = "noreferrer";
      el.appendChild(document.createTextNode(" "));
      el.appendChild(link);
    }
  }
  // One GET of the JSON progress feed; resolves null on any error so
  // callers treat "daemon briefly gone" (mid-rebuild) like any other
  // not-yet-ready poll rather than a hard failure.
  function fetchStatus(url) {
    return fetch(url, { headers: { "Accept": "application/json" } })
      .then(function (r) { if (!r.ok) { throw new Error(); } return r.json(); })
      .catch(function () { return null; });
  }
  var resourceShow = null;
  function resourceUsage() {
    var section = document.querySelector("[data-resources-url]");
    if (!section) { return; }
    var pending = false;
    function space(reading, available) {
      if (!reading) { return "Unavailable"; }
      var total = reading.total_bytes;
      var amount = available ? reading.available_bytes : total - reading.available_bytes;
      var units = ["B", "KiB", "MiB", "GiB", "TiB"];
      var unit = 0;
      while (total >= 1024 && unit < units.length - 1) {
        total /= 1024;
        amount /= 1024;
        unit += 1;
      }
      return amount.toFixed(1) + " / " + total.toFixed(1) + " " + units[unit]
        + (available ? " available" : " used");
    }
    function show(s) {
      s = s && s.ok ? s : {};
      var values = {
        cpu: s.cpu ? s.cpu.busy_percent + "% busy" : "Unavailable",
        memory: space(s.memory),
        disk: space(s.disk, true),
        sessions: s.sessions ? s.sessions.used + " / " + s.sessions.limit + " in use" : "Unavailable"
      };
      Object.keys(values).forEach(function (name) {
        section.querySelector('[data-resource="' + name + '"]').textContent = values[name];
      });
    }
    // The live feed pushes the same reading every few seconds; the poll
    // below is its fallback and stands down while the feed carries it.
    resourceShow = show;
    function refresh() {
      if (document.hidden || pending || feedCarries("resources")) { return; }
      pending = true;
      var controller = new AbortController();
      var timeout = window.setTimeout(function () { controller.abort(); }, 10000);
      fetch(section.getAttribute("data-resources-url"), {
        headers: { "Accept": "application/json" },
        cache: "no-store",
        signal: controller.signal
      }).then(function (r) {
        if (!r.ok) { throw new Error(); }
        return r.json();
      }).then(show).catch(function () {
        show(null);
      }).finally(function () {
        window.clearTimeout(timeout);
        pending = false;
      });
    }
    refresh();
    window.setInterval(refresh, 5000);
    document.addEventListener("visibilitychange", refresh);
  }

  // The daemon can decide the current URL is no longer the right page:
  // /<user>/ redirects to the settings page once the last session is gone.
  // Splicing fragments out of THAT answer patches nothing — applyDoc skips an
  // id the other document does not have — so a stale fragment (a session
  // that no longer exists, an armed "Close?" tab-close pill — issue #579)
  // would sit there until someone reloaded by hand. Follow the redirect for
  // real instead, whether the request was this page's own re-fetch or a
  // form POST that ended up somewhere else.
  function settleRedirect(fetchPromise, here) {
    return fetchPromise.then(function (r) {
      if (r.redirected && new URL(r.url).pathname !== here) {
        window.location.replace(r.url);
        return null;
      }
      return r.text();
    });
  }
  // Re-fetch the page this script is running on. `sections` names the
  // regions the caller will keep: the daemon then renders only those
  // (X-Agent-Box-Sections), which skips the webhook, email and sign-in
  // probes that a region nobody keeps would cost. A page that does not know
  // the header (the workspace) answers in full, which is still correct.
  var SECTIONS_HEADER = "X-Agent-Box-Sections";
  function sectionHeaders(sections) {
    var headers = {};
    if (sections) { headers[SECTIONS_HEADER] = sections.join(" "); }
    return headers;
  }
  function fetchPage(sections) {
    var here = window.location.pathname;
    return settleRedirect(
      fetch(here + window.location.search, { headers: sectionHeaders(sections) }),
      here);
  }
  var SESSION_REGIONS = ["msg-slot", "restart-banner", "sessions-list", "tab-bar"];
  var CONNECT_REGIONS = ["msg-slot", "restart-banner", "connect-list"];
  // Re-fetch the current page and patch the live session list/tabs, so
  // the visible list tracks a restart even when nothing was "starting"
  // at submit time (which is what otherwise gates schedulePoll).
  function pollPageOnce() {
    return fetchPage(SESSION_REGIONS)
      .then(function (t) {
        if (t === null) { return; }
        applyRefreshDoc(parseHTML(t), ["restart-banner", "sessions-list", "tab-bar"]);
        wsSync();
      })
      .catch(function () {});
  }
  // Coalescing wrapper for the live feed, which can report a burst of
  // changes (a session added, then coming live a beat later): one
  // re-fetch shortly after the last of them, instead of one each.
  // Deliberately not an in-flight guard — a request that never settles
  // would wedge every later refresh, which is the exact staleness this
  // whole feed exists to prevent.
  var refreshTimer = null;
  function scheduleRefresh() {
    if (refreshTimer) { return; }
    refreshTimer = window.setTimeout(function () {
      refreshTimer = null;
      pollPageOnce();
    }, 150);
  }

  // After "Update agent-box": watch the update oneshot from `baseline` (its
  // start time before we triggered) until a strictly newer run
  // finishes. The rebuild may restart this daemon, so a failed fetch is
  // "still rebuilding", not an error.
  function watchUpdate(url, baseline, rev0) {
    var el = document.getElementById("update-status");
    if (!el) { return; }
    var tries = 0, MAX = 300;             // ~12 min at 2.5s
    setStatus(el, "checking", "Starting update…");
    (function tick() {
      if (tries++ > MAX) {
        setStatus(el, "blocked", "Update still running. Check again shortly.");
        return;
      }
      fetchStatus(url).then(function (s) {
        if (!s || !s.update) {           // daemon switching, or no unit to watch
          setStatus(el, "checking", "Applying the update...");
          window.setTimeout(tick, 2500);
          return;
        }
        var u = s.update;
        if (u.active === "activating" || u.active === "active") {
          setStatus(el, "available", "Update in progress…");
          window.setTimeout(tick, 2500);
          return;
        }
        if (u.since > baseline) {        // a newer run started and is no longer active → done
          if (u.active === "failed" || u.result !== "success") {
            setStatus(el, "blocked", "Update failed. Try again or ask an administrator.");
          } else if (s.rev && rev0 && s.rev !== rev0) {
            var repo = el.getAttribute("data-repo");
            var short = s.rev.slice(0, 12);
            if (repo) {
              var href = "https://github.com/" +
                repo.split("/").map(encodeURIComponent).join("/") +
                "/commit/" + encodeURIComponent(s.rev);
              setStatus(el, "current", "Updated — now at " + short + ".", "View commit", href);
            } else {
              setStatus(el, "current", "Updated — now at " + short + ".");
            }
          } else {
            setStatus(el, "current", "Update finished.");
          }
          return;
        }
        setStatus(el, "checking", "Starting update…");   // triggered, run not registered yet
        window.setTimeout(tick, 2500);
      });
    })();
  }
  // After "Restart all": watch the live session count recover. Wait to
  // see it dip below the configured count before declaring success, so
  // the pre-kill "all live" state isn't misread as "done".
  function watchRestart(url) {
    var el = document.getElementById("restart-status");
    if (!el) { return; }
    var dipped = false, tries = 0, MAX = 40;   // ~100s at 2.5s
    setStatus(el, "checking", "Restarting sessions…");
    (function tick() {
      if (tries++ > MAX) {
        setStatus(el, "blocked", "Still restarting — check the session list.");
        return;
      }
      pollPageOnce();
      fetchStatus(url).then(function (s) {
        if (!s || !s.sessions) { window.setTimeout(tick, 2500); return; }
        var conf = s.sessions.configured, live = s.sessions.live;
        if (conf === 0) { setStatus(el, "current", "Restart requested."); return; }
        if (live < conf) { dipped = true; }
        if (dipped && live >= conf) {
          setStatus(el, "current", "All sessions restarted.");
          return;
        }
        window.setTimeout(tick, 2500);
      });
    })();
  }

  // The one Danger-zone action whose progress cannot be polled: the box
  // takes this daemon down with it. So this watcher looks for the
  // OPPOSITE of the other two — the status feed has to go AWAY first,
  // and only a poll that succeeds AFTER that dip means the box is back.
  // Without the dip requirement the first poll, answered by the daemon
  // that is still shutting down, would report success and reload into a
  // page that is about to vanish.
  function watchReboot(url) {
    var el = document.getElementById("reboot-status");
    if (!el) { return; }
    var dipped = false, tries = 0, MAX = 240;   // ~10 min at 2.5s
    setStatus(el, "checking", "Restarting. This page will come back by itself...");
    (function tick() {
      if (tries++ > MAX) {
        setStatus(el, "blocked",
                  "Agent-box has not come back. Ask an administrator to check it.");
        return;
      }
      fetchStatus(url).then(function (s) {
        if (!s) { dipped = true; window.setTimeout(tick, 2500); return; }
        if (dipped) { window.location.reload(); return; }
        window.setTimeout(tick, 2500);
      });
    })();
  }

  // The page itself never waits on GitHub. Once it is visible, make a
  // single compare request: GitHub reports whether repository HEAD is
  // ahead of the running revision and provides the commit count. The
  // rendered compare link remains useful if the request is blocked or
  // rate-limited.
  function checkForUpdate() {
    var el = document.getElementById("update-status");
    if (!el) { return; }
    var repo = el.getAttribute("data-repo");
    var rev = el.getAttribute("data-rev");
    var fallback = el.getAttribute("data-compare-url");
    if (!repo || !rev || !fallback) { return; }

    function show(state, text, linkText, href) {
      el.setAttribute("data-state", state);
      el.textContent = text;
      if (linkText && href) {
        var link = document.createElement("a");
        link.href = href;
        link.textContent = linkText;
        link.rel = "noreferrer";
        el.appendChild(document.createTextNode(" "));
        el.appendChild(link);
      }
    }

    var repoPath = repo.split("/").map(encodeURIComponent).join("/");
    var api = "https://api.github.com/repos/" + repoPath +
              "/compare/" + encodeURIComponent(rev) + "...HEAD";
    show("checking", "Checking GitHub for agent-box updates…");
    fetch(api, {
      credentials: "omit",
      headers: { "Accept": "application/vnd.github+json" },
      referrerPolicy: "no-referrer"
    })
      .then(function (r) {
        if (!r.ok) { throw new Error("GitHub returned " + r.status); }
        return r.json();
      })
      .then(function (result) {
        if (result.status === "identical") {
          show("current", "Agent-box is up to date.");
          return;
        }
        if (result.status === "ahead") {
          var count = Number(result.ahead_by) || 0;
          var commits = count ? count + " commit" + (count === 1 ? "" : "s") : "new commits";
          var head = result.head_commit && result.head_commit.sha;
          var href = head
            ? "https://github.com/" + repoPath + "/compare/" +
              encodeURIComponent(rev) + "..." + encodeURIComponent(head)
            : fallback;
          show("available", "Agent-box update available: " + commits + ".", "View changes", href);
          return;
        }
        show("blocked", "Automatic agent-box update unavailable.", "Compare revisions", fallback);
      })
      .catch(function () {
        show("unknown", "Couldn’t check agent-box updates.", "Check GitHub", fallback);
      });
  }

  var pollLeft = 0;
  var pollTimer = null;
  function schedulePoll() {
    if (pollTimer || pollLeft <= 0) { return; }
    if (!document.querySelector(
          "#sessions-list [data-state=starting], #tab-bar [data-state=starting]")) { return; }
    pollLeft -= 1;
    pollTimer = window.setTimeout(function () {
      pollTimer = null;
      // Keep the query string: on the workspace it carries ?tab=, so
      // the fetched tab bar marks the same tab current.
      fetchPage(SESSION_REGIONS)
        .then(function (t) {
          if (t === null) { return; }
          applyRefreshDoc(parseHTML(t), ["restart-banner", "sessions-list", "tab-bar"]);
          wsSync();
          schedulePoll();
        });
    }, 2500);
  }
  // The burst poll is the no-feed fallback for "starting" → "live"; with
  // the live feed attached the daemon reports that transition itself.
  // Guided sign-in (issues #207, #208, #313). While a card is
  // mid-flight its state moves without this page posting anything: the
  // CLI prints its URL a beat after start, and the sign-in itself
  // completes in another tab entirely. So check in while it reports
  // itself busy, and stop as soon as it does not — there is nothing to
  // watch on a page whose cards are all settled.
  //
  // The check-in itself is cheap on purpose: {BASE}/status's fingerprint
  // is a few bytes, versus the whole rendered page. Most ticks find the
  // operator still mid-flow with nothing yet to show (typing a code,
  // waiting on the provider), so this used to re-fetch and re-morph the
  // entire page every 2.5s regardless. Now that only happens once the
  // fingerprint actually moves — data-fp travels with the morph, so the
  // next tick compares against whatever was last rendered.
  var connectTimer = null;
  function connectBusy() {
    var el = document.getElementById("connect-list");
    return !!el && el.getAttribute("data-busy") === "1";
  }
  // Fetch only the cards (and the banner a settled sign-in can raise) when
  // the cards' fingerprint moved. Shared by the poll below and the feed.
  //
  // One fetch at a time: two in flight can land out of order, and the older
  // answer would morph a finished sign-in back to an earlier step with no
  // later frame to correct it (the daemon sends a fingerprint once). A
  // fingerprint that arrives meanwhile is remembered and fetched next. A
  // failed fetch is retried a few times, for the same reason: nothing else
  // would send that fingerprint again while the stream stays up.
  var connectWanted = null, connectBusyFetch = null, connectRetries = 0;
  var CONNECT_RETRY_MS = 2500, CONNECT_RETRY_MAX = 4;
  function connectSaw(fp) {
    if (fp) { connectWanted = fp; }
    if (connectBusyFetch) { return connectBusyFetch; }
    var el = document.getElementById("connect-list");
    var asked = connectWanted;
    if (!el || !asked || asked === el.getAttribute("data-fp")) {
      return Promise.resolve();
    }
    connectBusyFetch = fetchPage(CONNECT_REGIONS)
      // A settled connection can produce page-level feedback (for
      // example, which sessions a fresh sign-in restarted). Morph the
      // banner slot with the card state so that result appears where every
      // other transient action message lives (issue #835).
      .then(function (t) {
        if (t) { applyRefreshDoc(parseHTML(t), ["restart-banner", "connect-list"]); }
        connectRetries = 0;
        return true;
      }, function () { return false; })
      .then(function (ok) {
        connectBusyFetch = null;
        if (connectWanted !== asked) { return connectSaw(); }
        if (!ok && connectRetries < CONNECT_RETRY_MAX) {
          connectRetries += 1;
          window.setTimeout(function () { connectSaw(); }, CONNECT_RETRY_MS);
        }
      });
    return connectBusyFetch;
  }
  // The fallback for a page with no live feed: with the feed carrying the
  // "connect" topic, the daemon watches a busy card itself and this stops.
  function connectPoll() {
    if (connectTimer || !connectBusy() || feedCarries("connect")) { return; }
    connectTimer = window.setTimeout(function () {
      connectTimer = null;
      if (feedCarries("connect")) { return; }
      if (document.hidden) { connectPoll(); return; }
      var el = document.getElementById("connect-list");
      var url = el && el.getAttribute("data-status");
      if (!url) { connectPoll(); return; }
      fetchStatus(url)
        .then(function (s) { return connectSaw(s && s.connect_fp); })
        .catch(function () {})
        .then(function () { connectPoll(); });
    }, 2500);
  }

  function startPolling(n) {
    if (liveFeed) { return; }
    pollLeft = n;
    schedulePoll();
  }

  // Live session feed. Sessions also change from OUTSIDE this page — the
  // agent-box-session CLI, an agent adding a helper for itself, another
  // browser tab, the supervisor bringing a listed session up — and the
  // page used to see none of that until a reload. The daemon streams a
  // fingerprint of the session state; whenever it differs from the one
  // this HTML was rendered with, re-fetch and patch (same swap the form
  // posts do). The fingerprint, not the state itself, is what travels:
  // rendering stays server-side and nothing sensitive crosses the feed.
  var liveFeed = false;
  // Which topics the open stream carries. The settings page also asks for
  // "resources" (the usage panel's numbers) and "connect" (the sign-in
  // cards' fingerprint), each of which replaces a poll. Resources frames
  // arrive every few seconds, so they double as a heartbeat: a stream that
  // went quiet for FEED_STALE_MS died without an error event, and the polls
  // come back until it reconnects.
  var feedTopics = {};
  var lastFrame = 0;
  var FEED_STALE_MS = 15000;
  function feedCarries(topic) {
    if (!feedTopics[topic]) { return false; }
    return !feedTopics.resources || Date.now() - lastFrame < FEED_STALE_MS;
  }
  var probeTimer = null, probeEvery = 0;
  var NO_FEED_MS = 5000;    // no stream: the fingerprint poll IS the feed
  var BACKSTOP_MS = 30000;  // stream up: slow re-check, so nothing can stick
  function liveUpdates() {
    var meta = document.querySelector('meta[name="agent-box-events"]');
    var url = meta && meta.getAttribute("content");
    if (!url) { return; }
    var seen = meta.getAttribute("data-fp") || "";
    function saw(fp) {
      if (!fp || fp === seen) { return; }
      seen = fp;
      scheduleRefresh();
    }
    // One-shot fingerprint: a small JSON reply that only costs a page
    // re-fetch when it actually moved.
    function probe() {
      fetch(url + "?poll=1", { headers: { "Accept": "application/json" } })
        .then(function (r) { return r.json(); })
        .then(function (s) { saw(s && s.fp); })
        .catch(function () {});
    }
    // Probing keeps running even with the stream up, just slowly: a
    // stream can die in ways neither end notices (a proxy dropping an
    // idle connection, a laptop resuming from sleep), and a workspace
    // that silently stopped updating is the bug this all fixes. Paused
    // while the tab is hidden — nothing to repaint there — with a probe
    // on the way back, which is also the resume-from-sleep catch-up.
    function setProbe(ms) {
      if (probeEvery === ms) { return; }
      probeEvery = ms;
      if (probeTimer) { window.clearInterval(probeTimer); }
      probeTimer = window.setInterval(function () {
        if (!document.hidden) { probe(); }
        // A stream that went stale hands a busy card back to its poll.
        connectPoll();
      }, ms);
    }
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden) { probe(); }
    });
    setProbe(NO_FEED_MS);
    if (!window.EventSource) { return; }
    // One stream per page. It is another multiplexed h2 stream on any
    // real box (Caddy always serves TLS); only a plain-HTTP dev rig
    // spends a whole connection out of the browser's per-origin six on
    // it, alongside each pane's terminal WebSocket.
    var topics = ["sessions"];
    if (document.querySelector("[data-resources-url]")) { topics.push("resources"); }
    if (document.getElementById("connect-list")) { topics.push("connect"); }
    var es = new EventSource(url + "?topics=" + topics.join(","));
    // feedCarries() calls a stream stale after FEED_STALE_MS; check that
    // often enough that a busy card goes back to its poll promptly, rather
    // than at the next 30s backstop probe. connectPoll() is a no-op unless a
    // card is busy and the feed is not carrying it.
    window.setInterval(connectPoll, NO_FEED_MS);
    es.onopen = function () {
      liveFeed = true;
      lastFrame = Date.now();
      topics.forEach(function (t) { feedTopics[t] = true; });
      setProbe(BACKSTOP_MS);
    };
    function frame(e) {
      lastFrame = Date.now();
      try { return JSON.parse(e.data); } catch (err) { return null; }
    }
    es.addEventListener("sessions", function (e) {
      var s = frame(e);
      saw(s && s.fp);
    });
    es.addEventListener("resources", function (e) {
      var s = frame(e);
      if (s && resourceShow) { resourceShow(s); }
    });
    es.addEventListener("connect", function (e) {
      var s = frame(e);
      connectSaw(s && s.fp);
    });
    es.onerror = function () {
      // A dropped stream reconnects on its own (a box update restarts
      // the daemon under us, routinely) and the daemon replays the
      // current fingerprint on connect. CLOSED means it could not be
      // established at all — too many streams open, or a proxy that
      // will not stream — and per spec it never retries, so the poll
      // goes back to being the feed.
      liveFeed = false;
      feedTopics = {};
      if (es.readyState === EventSource.CLOSED) { setProbe(NO_FEED_MS); }
      connectPoll();
    };
  }

  // Tabbed terminal workspace (the HOME root page, issue #119). The
  // server renders tabs as plain ?tab= links and only the selected
  // pane; this upgrades clicks to client-side switching, creating
  // panes lazily on first activation and keeping them mounted after,
  // so background sessions stay attached like a terminal app's tabs.
  // Everything re-queries the DOM — polling replaces #tab-bar
  // wholesale, and a pane may be a placeholder until its session is
  // live (the ttyd attach wrapper errors out on a session that does
  // not exist yet).
  function tabBar() { return document.getElementById("tab-bar"); }
  function tabNames() {
    var bar = tabBar();
    if (!bar) { return []; }
    return [].slice.call(bar.querySelectorAll(".tab[data-tab]")).map(function (t) {
      return t.getAttribute("data-tab");
    });
  }
  function tabEl(name) {
    var bar = tabBar();
    return bar ? bar.querySelector('.tab[data-tab="' + name + '"]') : null;
  }
  function tabState(name) {
    var t = tabEl(name);
    var s = t ? t.querySelector("[data-state]") : null;
    return s ? s.getAttribute("data-state") : "";
  }
  function placeholderText(name) {
    // Mirrors render_pane: a stopped session is not coming up on its
    // own, so don't promise that it is starting.
    return paneState(name) === "stopped"
      ? name + " is stopped — nothing starts it on its own."
      : name + " is starting…";
  }
  function startForm(name) {
    // The Start button render_pane puts in a stopped pane, built the same
    // way here: a pane this script swapped in must carry it too, or the
    // button is there until the first live-feed refresh and gone after it.
    // A real form, posting the route the session row posts to, with the
    // same back=workspace field, so the redirect lands back on the
    // workspace with this tab up.
    var f = document.createElement("form");
    f.className = "inline";
    f.method = "post";
    f.action = (tabBar().getAttribute("data-sess-base") || "") +
               "/sessions/restart";
    var hidden = document.createElement("input");
    hidden.type = "hidden";
    hidden.name = "name";
    hidden.value = name;
    // Where to come back to, named the way render_pane names it: /<user>/
    // is a workspace for every user, and the route's own default is the
    // settings page for anyone but the primary one.
    var back = document.createElement("input");
    back.type = "hidden";
    back.name = "back";
    back.value = "workspace";
    var btn = document.createElement("button");
    btn.type = "submit";
    btn.className = "btn small";
    btn.textContent = "Start";
    f.appendChild(hidden);
    f.appendChild(back);
    f.appendChild(btn);
    return f;
  }
  function paneState(name) {
    // The three states a pane is built for; data-ph records which one the
    // mounted pane belongs to, on the iframe as much as on a placeholder.
    //
    // The SERVER decides it (pane_state in the daemon) and stamps it on the
    // tab, because "is the pane attachable" is not the question the tab's
    // coloured dot answers: a session whose agent crashed keeps a live tmux
    // session holding the post-mortem shell, so its dot reads `died` while
    // its pane is `live` (issue #516). Deriving the pane from the dot here
    // put the two sides out of step — the first live-feed refresh replaced
    // that shell with a "starting…" placeholder and threw away the one
    // surface that says WHY (CodeRabbit on PR #522).
    var t = tabEl(name);
    var el = t ? t.querySelector("[data-pane-state]") : null;
    var ps = el ? el.getAttribute("data-pane-state") : null;
    if (ps) { return ps; }
    // Markup rendered before that stamp existed: fall back to the dot,
    // which agrees with the server for every state except `died`.
    var st = tabState(name);
    if (st === "live" || st === "died") { return "live"; }
    return st === "stopped" ? "stopped" : "starting";
  }
  // Which layout the page is in, and the URL that says so. `tabs` is the
  // absence of the parameter (see view_href in the daemon), so a tab's own
  // href keeps the shape it has always had.
  function wsView() {
    return document.body.getAttribute("data-view") === "grid" ? "grid" : "tabs";
  }
  function wsUrl(name, view) {
    var q = name ? "?tab=" + encodeURIComponent(name) : "";
    if (view === "grid") { q = (q ? q + "&" : "?") + "view=grid"; }
    return tabBar().getAttribute("data-term-base") + q;
  }
  // The box around a pane, carrying the caption that names it. One cell
  // shape for both layouts: the grid re-lays the cells that are already
  // mounted instead of mounting a set of its own, because a session is a
  // live tmux client and tmux sizes a window to its most recently used
  // client: two attachments of one session would fight over its size.
  function ensureCell(name) {
    var cell = document.querySelector('#panes .cell[data-cell="' + name + '"]');
    if (!cell) {
      cell = document.createElement("div");
      cell.className = "cell";
      cell.setAttribute("data-cell", name);
      // CLONED from a caption already on the page rather than built from
      // scratch: the server renders one cell on every load, so there is
      // always one to copy, and copying is what keeps the expand icon in
      // the daemon instead of in a second copy here.
      var tpl = document.querySelector("#panes .cell-head");
      var head;
      if (tpl) {
        head = tpl.cloneNode(true);
      } else {
        head = document.createElement("a");
        head.className = "cell-head";
        var dotEl = document.createElement("span");
        dotEl.className = "state";
        var nameEl = document.createElement("span");
        nameEl.className = "cell-name";
        head.appendChild(dotEl);
        head.appendChild(nameEl);
      }
      var label = "Open " + name + " full size";
      head.setAttribute("data-open", name);
      head.href = wsUrl(name, "tabs");
      head.title = label;
      head.setAttribute("aria-label", label);
      head.querySelector(".cell-name").textContent = name;
      cell.appendChild(head);
      cell.appendChild(closeForm(name));
      document.getElementById("panes").appendChild(cell);
    }
    // The dot is the tab's, read back on every sync: the live feed morphs
    // the tab bar and never touches #panes, so this is where a session
    // that has since died or stopped reaches its caption.
    var dot = cell.querySelector(".cell-head .state");
    if (dot) { dot.setAttribute("data-state", tabState(name) || "starting"); }
    return cell;
  }
  // A tile's close (x), the same form the tab carries (see render_cell):
  // built rather than cloned, because the one on the page belongs to some
  // other session and a stale hidden name is exactly the wrong thing to
  // post to a delete route.
  function closeForm(name) {
    var f = document.createElement("form");
    f.className = "cell-close";
    f.method = "post";
    f.action = (tabBar().getAttribute("data-sess-base") || "") +
      "/sessions/delete";
    var hidden = document.createElement("input");
    hidden.type = "hidden";
    hidden.name = "name";
    hidden.value = name;
    var b = document.createElement("button");
    b.type = "submit";
    b.className = "tab-x";
    b.setAttribute("data-close", name);
    b.setAttribute("aria-label", "Close " + name);
    b.title = "Close " + name;
    b.textContent = "×";
    f.appendChild(hidden);
    f.appendChild(b);
    return f;
  }
  // Tiles read in tab order however they were mounted: the server renders
  // the selected session's cell and this script appends the rest as they
  // are first shown, so DOM order is arrival order. Done with CSS `order`
  // and never by moving the element. Re-inserting an iframe RELOADS it,
  // which would drop the terminal inside.
  //
  // EVERY cell, every time, or the pass makes things worse than it found
  // them: a cell left without an `order` keeps the initial value 0 and so
  // sorts ahead of the ones that were given theirs.
  function wsOrder() {
    var names = tabNames();
    document.querySelectorAll("#panes .cell[data-cell]").forEach(function (c) {
      var i = names.indexOf(c.getAttribute("data-cell"));
      c.style.order = String(i < 0 ? names.length : i);
    });
  }
  // How many columns the grid gets. CSS auto-fit alone cannot answer this:
  // it fills a row with as many 320px tracks as fit and never looks at the
  // height, so four sessions on a wide monitor came out as one row of four
  // tall slivers, where anyone would lay them out 2x2. So pick the column
  // count the way a video-call grid does: for each candidate, the largest
  // terminal-shaped box (TILE_ASPECT) that fits in one cell, and keep the
  // count whose box is biggest. Four panes: 2x2 on a desktop window, one
  // column of four on a phone (TILE_MIN_W allows only one column there),
  // 2x2 on a phone held sideways. Rows that do not fit at TILE_MIN_H
  // scroll rather than shrink past a readable terminal.
  //
  // The scriptless grid keeps the CSS auto-fit (see settings.css): this
  // only ever REFINES a layout that already works without it.
  var TILE_MIN_W = 320, TILE_MIN_H = 160, TILE_ASPECT = 1.6, TILE_GAP = 8;
  function gridShape(n, w, h) {
    var maxCols = Math.max(1, Math.floor((w + TILE_GAP) / (TILE_MIN_W + TILE_GAP)));
    var best = { cols: 1, rows: n, score: -1 };
    for (var c = 1; c <= Math.min(n, maxCols); c++) {
      var r = Math.ceil(n / c);
      var cw = (w - (c - 1) * TILE_GAP) / c;
      var ch = Math.max(TILE_MIN_H, (h - (r - 1) * TILE_GAP) / r);
      var score = Math.min(cw / TILE_ASPECT, ch);
      // On a tie, fewer rows win. Ties are what the row floor produces: in a
      // short pane every candidate bottoms out at TILE_MIN_H, and keeping
      // the first would stack all the tiles in one scrolling column when
      // the width had room for them side by side (CodeRabbit on PR #745).
      if (score > best.score ||
          (score === best.score && r < best.rows)) {
        best = { cols: c, rows: r, score: score };
      }
    }
    return best;
  }
  function wsTile() {
    var panes = document.getElementById("panes");
    if (!panes) { return; }
    var cells = Array.prototype.slice.call(
      panes.querySelectorAll(".cell[data-cell]"));
    cells.forEach(function (c) { c.style.gridColumn = ""; });
    if (wsView() !== "grid" || !cells.length) {
      panes.removeAttribute("data-cols");
      panes.style.removeProperty("--cols");
      panes.style.removeProperty("--rows");
      return;
    }
    var cs = window.getComputedStyle(panes);
    var w = panes.clientWidth -
      parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight);
    var h = panes.clientHeight -
      parseFloat(cs.paddingTop) - parseFloat(cs.paddingBottom);
    if (!(w > 0 && h > 0)) { return; }
    var shape = gridShape(cells.length, w, h);
    panes.setAttribute("data-cols", String(shape.cols));
    panes.style.setProperty("--cols", String(shape.cols));
    panes.style.setProperty("--rows", String(shape.rows));
    // A short last row: its final tile (in tab order - see wsOrder) spans
    // the leftover columns, the way tmux's own tiled layout does, instead
    // of leaving a hole in the corner of the grid.
    var spare = shape.cols * shape.rows - cells.length;
    if (spare > 0) {
      var last = cells.reduce(function (a, b) {
        // >= so that with no `order` set yet (a server-rendered grid is
        // already in tab order) the last in the DOM is the last tile.
        return Number(b.style.order) >= Number(a.style.order) ? b : a;
      });
      last.style.gridColumn = "span " + (spare + 1);
    }
  }
  // ttyd's keys and mouse events stay inside its same-origin iframe. Listen
  // there without cancelling anything: Ctrl+C must still reach the terminal,
  // and clipboard shortcuts must keep the browser's normal behavior.
  var copyHintFrames = new WeakSet(), copyHintDocs = new WeakSet();
  var copyHint = null, copyHintTimer = null, copyHintPane = null;
  var copyHintMac = /Mac|iPhone|iPad|iPod/.test(navigator.platform);
  function hideCopyHint() {
    if (copyHint) { copyHint.hidden = true; }
    window.clearTimeout(copyHintTimer);
    copyHintPane = null;
  }
  function placeCopyHint(frame, point) {
    var rect = frame.getBoundingClientRect();
    var x = rect.left + (point ? point.x : rect.width / 2);
    var y = rect.top + (point ? point.y : rect.height / 2);
    var w = copyHint.offsetWidth, h = copyHint.offsetHeight;
    copyHint.style.left = Math.max(8, Math.min(x + 14, window.innerWidth - w - 8)) + "px";
    // Flip above the pointer near the bottom edge.
    y = y + 18 + h > window.innerHeight - 8 ? y - h - 12 : y + 18;
    copyHint.style.top = Math.max(8, Math.min(y, window.innerHeight - h - 8)) + "px";
  }
  function watchCopyHint(frame) {
    if (copyHintFrames.has(frame)) { return; }
    copyHintFrames.add(frame);
    function bind() {
      var doc, win;
      try { doc = frame.contentDocument; win = frame.contentWindow; }
      catch (err) { return; }
      if (!doc || copyHintDocs.has(doc)) { return; }
      copyHintDocs.add(doc);
      var point = null;
      function selected() {
        // xterm paints its own selection; window.getSelection alone misses
        // it. ttyd exposes the terminal as window.term.
        return (win.term && win.term.hasSelection()) ||
          String(win.getSelection()).length > 0 ||
          String(window.getSelection()).length > 0;
      }
      doc.addEventListener("mousemove", function (e) {
        point = { x: e.clientX, y: e.clientY };
        if (copyHintPane === frame) { placeCopyHint(frame, point); }
      });
      doc.addEventListener("keydown", function (e) {
        var key = e.key.toLowerCase();
        var shortcut = (key === "c" || key === "v" || e.code === "KeyC" || e.code === "KeyV") &&
          (copyHintMac ? e.metaKey : e.ctrlKey);
        var command = copyHintMac && key === "meta" && !e.shiftKey;
        var field = e.target.closest && e.target.closest("input,textarea,select,[contenteditable]");
        if (e.altKey || (copyHintMac && e.ctrlKey) ||
            (!copyHintMac && e.metaKey) || !(shortcut || command) ||
            (field && !field.closest(".xterm")) || selected()) {
          hideCopyHint();
          return;
        }
        if (e.repeat) { return; }
        if (!copyHint) {
          copyHint = document.createElement("div");
          copyHint.id = "terminal-copy-hint";
          copyHint.setAttribute("role", "status");
          document.body.appendChild(copyHint);
          copyHint.textContent = "Hold " + (copyHintMac ? "Option" : "Shift") +
            " while dragging to select and copy terminal text.";
        }
        copyHint.hidden = false;
        copyHintPane = frame;
        placeCopyHint(frame, point);
        window.clearTimeout(copyHintTimer);
        copyHintTimer = window.setTimeout(hideCopyHint, 4000);
      }, true);
      doc.addEventListener("mousedown", hideCopyHint, true);
      doc.addEventListener("selectionchange", function () {
        if (selected()) { hideCopyHint(); }
      });
      doc.addEventListener("mouseleave", hideCopyHint);
      win.addEventListener("blur", hideCopyHint);
    }
    frame.addEventListener("load", function () { hideCopyHint(); bind(); });
    bind();
  }
  window.addEventListener("resize", hideCopyHint);
  document.addEventListener("scroll", hideCopyHint, true);
  document.addEventListener("mousedown", hideCopyHint, true);
  function ensurePane(name) {
    var cell = ensureCell(name);
    var cur = cell.querySelector('.pane[data-pane="' + name + '"]');
    // Keep a pane only while the state it was built for still holds. An
    // iframe used to be exempt from that, so it outlived the session
    // inside it: once a live session stopped (clean exit, or a stop from
    // the CLI), the pane went on showing a terminal wired to a tmux
    // session that no longer existed — the attach wrapper's "no session
    // named X" dead end — and starting it again never swapped in a fresh
    // iframe, which is what made a working Start look broken (issue #241).
    var want = paneState(name);
    // Panes rendered before this stamp existed are server-rendered iframes.
    // The data-pane stamp is not enough for a live pane. An iframe's browsing
    // context can be restored independently of the parent document (or left
    // on an older history entry), so the node can still SAY `codex` while its
    // src and loaded document point at `claude`. Reconciliation used to keep
    // that lie forever, leaving two web tiles attached to the first tmux
    // session (issue #855).
    var liveSrc = tabBar().getAttribute("data-term-base") +
                  encodeURIComponent(name) + "/";
    var routeMatches = true;
    if (cur && want === "live") {
      routeMatches = cur.tagName === "IFRAME" &&
        cur.getAttribute("src") === liveSrc;
      // A restored subframe may have the right src ATTRIBUTE but a different
      // live history entry. about:blank is the ordinary not-loaded-yet state,
      // so accept it; every loaded ttyd document is same-origin and readable.
      if (routeMatches) {
        try {
          var loaded = cur.contentWindow.location.href;
          routeMatches = loaded === "about:blank" ||
            cur.contentWindow.location.pathname ===
              new URL(liveSrc, window.location.href).pathname;
        } catch (err) { routeMatches = false; }
      }
    }
    if (cur && (cur.getAttribute("data-ph") || "live") === want &&
        routeMatches) {
      // One cell owns one terminal. If an older reconciliation appended a
      // second pane after failing to find this stamped one, retire that extra
      // without touching the correctly routed iframe.
      cell.querySelectorAll(".pane").forEach(function (pane) {
        if (pane !== cur) { pane.remove(); }
      });
      if (cur.tagName === "IFRAME") { watchCopyHint(cur); }
      return cur;
    }
    var el;
    if (want === "live") {
      el = document.createElement("iframe");
      // data-term-base is this user's own path with its trailing slash;
      // a session hangs off it as a path segment, not a query.
      el.src = liveSrc;
      el.title = name + " terminal";
      el.setAttribute("allow", "clipboard-read; clipboard-write");
      el.className = "pane";
    } else {
      el = document.createElement("div");
      el.className = "pane placeholder";
      var msg = document.createElement("span");
      msg.className = "ph-msg";
      msg.textContent = placeholderText(name);
      el.appendChild(msg);
      if (want === "stopped") { el.appendChild(startForm(name)); }
    }
    el.setAttribute("data-ph", want);
    el.setAttribute("data-pane", name);
    // `active` is the CELL's, so a pane swapped in here carries no state
    // of its own and cannot disagree with the cell it lands in.
    if (cur) { cur.replaceWith(el); } else { cell.appendChild(el); }
    cell.querySelectorAll(".pane").forEach(function (pane) {
      if (pane !== el) { pane.remove(); }
    });
    if (el.tagName === "IFRAME") { watchCopyHint(el); }
    return el;
  }
  function wsSelect(name, focus) {
    var bar = tabBar();
    if (!bar || !tabEl(name)) { return; }
    bar.querySelectorAll(".tab").forEach(function (t) {
      if (t.getAttribute("data-tab") === name) { t.setAttribute("aria-current", "page"); }
      else { t.removeAttribute("aria-current"); }
    });
    var pane = ensurePane(name);
    var cell = pane.parentNode;
    document.querySelectorAll("#panes .cell").forEach(function (c) {
      c.classList.toggle("active", c === cell);
    });
    history.replaceState(null, "", wsUrl(name, wsView()));
    if (focus && pane.tagName === "IFRAME") {
      try { pane.contentWindow.focus(); } catch (err) { /* cross-origin never happens; be safe */ }
    }
  }
  // Switch layout and/or selected session in one move, without navigating:
  // following the toggle's href for real would tear down every attached
  // terminal on the page and re-attach it a moment later.
  // The layout switch, after a flip this script made: the icon follows
  // data-view in CSS, but the href and the accessible name are attributes
  // only the server would otherwise correct - and it corrects them on its
  // next render, which may be minutes away or never. Left alone, the button
  // kept offering the layout it was rendered with, so pressing it twice went
  // to the grid and stayed there.
  function wsRetag(view, name) {
    var a = document.querySelector("#tab-bar a.viewtog");
    if (!a) { return; }
    var to = view === "grid" ? "tabs" : "grid";
    var label = view === "grid" ? "Single pane" : "Grid: every session at once";
    a.setAttribute("data-view-to", to);
    a.setAttribute("href", wsUrl(name || wsActive(), to));
    a.setAttribute("title", label);
    a.setAttribute("aria-label", label);
  }
  function wsGo(name, view, focus) {
    var bar = tabBar();
    if (!bar) { return; }
    document.body.setAttribute("data-view", view);
    var target = tabEl(name) ? name : wsActive();
    // The grid shows every session, so anything not yet mounted is mounted
    // now; leaving it keeps every pane attached, as a background tab is.
    if (view === "grid") { tabNames().forEach(ensurePane); wsOrder(); }
    wsTile();
    if (target) { wsSelect(target, focus); }
    else { history.replaceState(null, "", wsUrl(null, view)); }
    wsRetag(view, target);
  }
  function wsActive() {
    var bar = tabBar();
    var t = bar ? bar.querySelector(".tab[aria-current]") : null;
    return t ? t.getAttribute("data-tab") : null;
  }
  function wsSync() {
    if (!tabBar()) { return; }
    // Drop cells whose sessions are gone; upgrade placeholders whose
    // sessions came live. No focus steal — the user may be typing.
    document.querySelectorAll("#panes .cell[data-cell]").forEach(function (c) {
      var name = c.getAttribute("data-cell");
      if (!tabEl(name)) { c.remove(); return; }
      ensurePane(name);
    });
    // A session added while the grid is open belongs on it straight away:
    // that is what the layout is for. The tab layout keeps mounting a pane
    // when it is first shown, so a load costs one terminal, not one each.
    if (wsView() === "grid") { tabNames().forEach(ensurePane); wsOrder(); }
    wsTile();
    var cur = wsActive();
    if (cur) { wsSelect(cur, false); }
    // The live feed re-renders the tab bar with the toggle as the SERVER
    // last saw the layout; put it back in step with the one showing.
    wsRetag(wsView(), cur);
  }
  document.addEventListener("click", function (e) {
    var t = e.target && e.target.closest ? e.target.closest("#tab-bar .tab[data-tab]") : null;
    if (!t) { return; }
    e.preventDefault();
    // A tab means one session, so it selects one and leaves the grid - the
    // same place its href goes with scripting off. In the grid the strip is
    // hidden (see settings.css), so this is the tab layout's own handler
    // there and the layout it names is the one already showing.
    wsGo(t.getAttribute("data-tab"), "tabs", true);
  });
  // The tab bar's layout toggle, and a grid tile's caption: the two ways
  // in and out of the grid. Both are real links (they work with scripting
  // off); intercepting them keeps the terminals attached.
  document.addEventListener("click", function (e) {
    var a = e.target && e.target.closest
      ? e.target.closest("#tab-bar a.viewtog") : null;
    if (!a) { return; }
    e.preventDefault();
    // Derived from the layout the page is IN rather than from the button's
    // own attribute, so the switch still switches even if that attribute is
    // momentarily stale (a live-feed re-render lands between the flip and
    // the next click, say).
    wsGo(wsActive(), wsView() === "grid" ? "tabs" : "grid", false);
  });
  document.addEventListener("click", function (e) {
    var h = e.target && e.target.closest
      ? e.target.closest("#panes .cell-head[data-open]") : null;
    if (!h) { return; }
    e.preventDefault();
    wsGo(h.getAttribute("data-open"), "tabs", true);
  });

  // Two-click close on the tab bar's x. Closing kills a live agent and
  // the button sits a few pixels from the session name, so the first
  // click only ARMS it (red "Close?" pill, see .tab-x.arm) and the
  // second lets the form submit for real — a confirm() dialog would be
  // both heavier and skipped entirely when scripting is off, whereas
  // here no-JS simply keeps the plain one-click POST.
  //
  // Anything that could leave a loaded gun on screen disarms: a
  // timeout, Escape, tabbing away, arming another tab, or any click
  // elsewhere. A tab-bar re-render (polling swaps #tab-bar wholesale)
  // detaches the button, which the isConnected check absorbs.
  var ARM_MS = 4000;   // long enough to read the pill and aim at it
  var SETTLE_MS = 350; // a double-click is not a considered confirmation
  var armedX = null;
  var armedAt = 0;
  var armTimer = null;
  function wrapOf(b) { return b.closest ? b.closest(".tab-wrap, .cell") : null; }
  function clearArm() {
    if (armTimer) { window.clearTimeout(armTimer); armTimer = null; }
    var b = armedX;
    armedX = null;
    return b;
  }
  function disarmX() {
    var b = clearArm();
    if (!b || !b.isConnected) { return; }
    var label = "Close " + b.getAttribute("data-close");
    var w = wrapOf(b);
    if (w) { w.classList.remove("arm"); }
    b.classList.remove("arm");
    b.textContent = "×";
    b.setAttribute("aria-label", label);
    b.setAttribute("title", label);
  }
  function armX(b) {
    disarmX();
    var hint = "Click again to close " + b.getAttribute("data-close");
    var w = wrapOf(b);
    armedX = b;
    armedAt = Date.now();
    if (w) { w.classList.add("arm"); }
    b.classList.add("arm");
    b.textContent = "Close?";
    b.setAttribute("aria-label", hint);
    b.setAttribute("title", hint);
    armTimer = window.setTimeout(disarmX, ARM_MS);
  }
  document.addEventListener("click", function (e) {
    var x = e.target && e.target.closest
      ? e.target.closest("#tab-bar .tab-x, #panes .tab-x") : null;
    // Second click on the armed button: fall through with no
    // preventDefault so the form submits (the submit handler below
    // upgrades it to fetch + patch, like every other form here). Only
    // the timer is dropped — the pill stays red until the patched tab
    // bar comes back, so the click has visible effect in flight.
    // Too soon after arming it is the tail of a double-click, not a
    // decision: swallow it and stay armed.
    if (x && x === armedX) {
      if (Date.now() - armedAt < SETTLE_MS) { e.preventDefault(); return; }
      clearArm();
      return;
    }
    disarmX();
    if (!x) { return; }
    e.preventDefault();
    armX(x);
  });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") { disarmX(); }
  });
  document.addEventListener("focusout", function (e) {
    if (armedX && e.target === armedX) { disarmX(); }
  });

  // The Webhook panel's copy buttons (payload URL, secret) and the
  // secret's Show toggle. The panel exists so the operator never needs a
  // shell here, and selecting a 60-character URL or a 32-hex secret by
  // hand — on a phone, in a terminal-shaped page — is the step that goes
  // wrong. With no JS the URL is still there to select; the secret is
  // not, and that is the cost of keeping it out of the HTML.
  function legacyCopy(text) {
    // navigator.clipboard needs a secure context; this is the fallback
    // for a plain-http dev rig, where it is simply absent. The textarea
    // must be in the document and selectable, so it is moved off-screen
    // rather than hidden — display:none has no selection to copy.
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "-1000px";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    var ok = false;
    try {
      ta.select();
      ta.setSelectionRange(0, ta.value.length);
      ok = document.execCommand("copy");
    } catch (err) { ok = false; }
    ta.remove();
    return ok;
  }
  function copyText(text) {
    if (!text) { return Promise.resolve(false); }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).then(
        function () { return true; },
        function () { return legacyCopy(text); });
    }
    return Promise.resolve(legacyCopy(text));
  }
  // The tick, and the reason a failure has to say so: a copy button that
  // looks identical whether or not the clipboard took the value sends the
  // operator to paste nothing into a sender's form.
  var COPIED_MS = 1500;
  function flashCopy(btn, ok) {
    var title = ok ? "Copied" : "Could not copy — select the value instead";
    btn.setAttribute("data-copied", ok ? "1" : "0");
    btn.setAttribute("title", title);
    window.setTimeout(function () {
      if (!btn.isConnected) { return; }
      btn.removeAttribute("data-copied");
      btn.setAttribute("title", "Copy to clipboard");
    }, COPIED_MS);
  }
  // Fetched per click and never kept: the value is in the clipboard or in
  // the row the operator revealed, and nowhere else in this page.
  function fetchSecret(url) {
    return fetch(url, { headers: { "Accept": "application/json" } })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (j) { return (j && j.ok && j.secret) || ""; })
      .catch(function () { return ""; });
  }
  document.addEventListener("click", function (e) {
    var b = e.target && e.target.closest ? e.target.closest(".icopy") : null;
    if (!b) { return; }
    e.preventDefault();
    var plain = b.getAttribute("data-copy");
    if (plain) { copyText(plain).then(function (ok) { flashCopy(b, ok); }); return; }
    var url = b.getAttribute("data-secret-url");
    if (!url) { return; }
    fetchSecret(url).then(function (secret) {
      if (!secret) { flashCopy(b, false); return; }
      return copyText(secret).then(function (ok) { flashCopy(b, ok); });
    });
  });
  document.addEventListener("click", function (e) {
    var b = e.target && e.target.closest ? e.target.closest("[data-reveal]") : null;
    if (!b) { return; }
    e.preventDefault();
    var row = b.closest(".wh-secret");
    var out = row ? row.querySelector("[data-secret-out]") : null;
    if (!out) { return; }
    if (out.hasAttribute("data-shown")) {
      out.textContent = out.getAttribute("data-mask") || "";
      out.removeAttribute("data-shown");
      b.textContent = "Show";
      b.setAttribute("title", "Show the secret");
      return;
    }
    fetchSecret(b.getAttribute("data-secret-url")).then(function (secret) {
      if (!out.isConnected) { return; }
      if (!secret) {
        b.setAttribute("title", "No secret yet. Connect the service first");
        return;
      }
      out.setAttribute("data-mask", out.textContent);
      out.textContent = secret;
      out.setAttribute("data-shown", "1");
      b.textContent = "Hide";
      b.setAttribute("title", "Hide the secret");
    });
  });

  // Dismissing the feedback banner ("Session added", "Key saved"…),
  // issue #246. Its x is a link back to the same page without the ?ok=
  // that raised it, which is how a scriptless browser dismisses; here
  // the click is intercepted so the banner just goes away — navigating
  // would reload the workspace and tear down every attached terminal.
  // The URL is rewritten to that same ok-less address, so a later
  // reload does not bring the dismissed banner back.
  document.addEventListener("click", function (e) {
    var x = e.target && e.target.closest ? e.target.closest(".msg-x") : null;
    if (!x) { return; }
    e.preventDefault();
    var msg = x.closest(".msg");
    if (msg) { msg.remove(); }
    try { history.replaceState(null, "", x.getAttribute("href")); } catch (err) { /* opaque origin */ }
  });

  // The editors render expanded (no-JS fallback); collapse them once
  // JS is live so the page opens in list-only, GitHub-style form.
  syncEditors();

  document.addEventListener("click", function (e) {
    var t = e.target && e.target.closest ? e.target.closest("[data-toggle],[data-edit]") : null;
    if (!t) { return; }
    var form = document.getElementById("secret-form");
    if (t.hasAttribute("data-edit")) {
      document.getElementById("secret-editor").hidden = false;
      form.reset();
      var key = form.querySelector("input[name=key]");
      key.value = t.getAttribute("data-edit");
      key.readOnly = true;
      form.querySelector("[name=value]").focus();
      syncEditors();
      return;
    }
    var el = document.getElementById(t.getAttribute("data-toggle"));
    if (!el) { return; }
    el.hidden = !el.hidden;
    syncEditors();
    if (!el.hidden && el.id === "secret-editor") {
      form.reset();
      var ki = form.querySelector("input[name=key]");
      ki.readOnly = false;
      ki.focus();
    }
  });

  // Harness settings and secrets are added and edited in one dialog, as in
  // GitHub's environment-secrets pane. On a saved profile the dialog posts to
  // the profile's own endpoint. On the Add profile form it stages the row
  // instead: the row keeps its name and value in hidden fields, so the one
  // Save of that form still sends everything, paired by index.
  var kvIndex = 0;
  function kvOpen(kind, profile, stageList, li) {
    var d = document.getElementById("kv-dialog");
    if (!d || !d.showModal) { return; }
    var f = d.querySelector("form");
    var secret = kind === "secret";
    f.reset();
    d.dataset.kind = kind;
    d._kvList = stageList || null;
    d._kvLi = li || null;
    f.action = d.dataset.base + (secret ? "/profiles/setsecret" : "/profiles/setkey");
    f.querySelector("[name=name]").value = profile || "";
    var envIn = f.querySelector("[data-kv-env]");
    var secIn = f.querySelector("[data-kv-secret]");
    envIn.hidden = envIn.disabled = secret;
    secIn.hidden = secIn.disabled = !secret;
    envIn.required = !secret;
    secIn.required = secret;
    var keyIn = f.querySelector("[name=key]");
    keyIn.readOnly = false;
    if (li) {
      keyIn.value = li.dataset.kvKey;
      keyIn.readOnly = true;
      (secret ? secIn : envIn).value = li.querySelector("[data-kv-v]").value;
    }
    d.querySelector("[data-kv-title]").textContent =
      (li ? "Edit " : "Add ") + (secret ? "secret" : "harness setting");
    d.showModal();
    (keyIn.readOnly ? (secret ? secIn : envIn) : keyIn).focus();
  }
  function kvEditSaved(btn) {
    var d = document.getElementById("kv-dialog");
    if (!d || !d.showModal) { return; }
    kvOpen(btn.getAttribute("data-kv-edit"), btn.getAttribute("data-kv-profile"));
    var f = d.querySelector("form");
    var keyIn = f.querySelector("[name=key]");
    keyIn.value = btn.getAttribute("data-kv-key");
    keyIn.readOnly = true;
    d.querySelector("[data-kv-title]").textContent =
      "Replace " + keyIn.value;
    f.querySelector(d.dataset.kind === "secret" ? "[data-kv-secret]" : "[data-kv-env]").focus();
  }
  function kvStageRow(d, kind, key, value) {
    var list = d._kvList;
    var li = d._kvLi;
    if (!li) {
      li = Array.prototype.find.call(list.children, function (c) { return c.dataset.kvKey === key; });
    }
    if (!li) {
      li = document.getElementById("kv-row-tpl").content.firstElementChild.cloneNode(true);
      kvIndex += 1;
      [["key", "k"], ["value", "v"]].forEach(function (p) {
        var t = document.createElement("textarea");
        t.hidden = true;
        t.name = kind + "_" + p[0] + "_" + kvIndex;
        t.setAttribute("data-kv-" + p[1], "");
        li.appendChild(t);
      });
      li.dataset.kvKind = kind;
      list.appendChild(li);
    }
    li.dataset.kvKey = key;
    li.querySelector("code").textContent = key;
    li.querySelector("[data-kv-k]").value = key;
    li.querySelector("[data-kv-v]").value = value;
    list.hidden = false;
  }
  document.addEventListener("click", function (e) {
    var add = e.target.closest("[data-kv-add]");
    if (add) {
      var kind = add.getAttribute("data-kv-add");
      if (add.hasAttribute("data-kv-stage")) {
        kvOpen(kind, "", add.closest("form").querySelector('[data-kv-list="' + kind + '"]'));
      } else {
        kvOpen(kind, add.getAttribute("data-kv-profile"));
      }
      return;
    }
    var edit = e.target.closest("[data-kv-edit]");
    if (edit) {
      var staged = edit.closest("[data-kv-staged]");
      if (staged) { kvOpen(staged.dataset.kvKind, "", staged.parentElement, staged); }
      else { kvEditSaved(edit); }
      return;
    }
    var del = e.target.closest("[data-kv-del]");
    if (del) {
      var li = del.closest("[data-kv-staged]");
      var ul = li.parentElement;
      li.remove();
      ul.hidden = !ul.children.length;
      return;
    }
    if (e.target.closest("[data-kv-cancel]")) {
      document.getElementById("kv-dialog").close();
    }
  });
  // Capture phase, so a staged save never reaches the page's own fetch
  // handler below, and a posted one closes the dialog as it goes.
  document.addEventListener("submit", function (e) {
    if (!e.target || e.target.id !== "kv-form") { return; }
    var d = document.getElementById("kv-dialog");
    if (d._kvList) {
      e.preventDefault();
      var f = e.target;
      var kind = d.dataset.kind;
      var val = f.querySelector(kind === "secret" ? "[data-kv-secret]" : "[data-kv-env]").value;
      kvStageRow(d, kind, f.querySelector("[name=key]").value.trim(), val);
    }
    setTimeout(function () { d.close(); }, 0);
  }, true);

  // Which page regions a form's answer can change, when that is known to be
  // fewer than all of them: the daemon then renders only those. A secret
  // changes its own list and the sign-in cards (a stored key can shadow a
  // sign-in); a sign-in action changes its card, the banner and maybe a
  // stored key (sign-out deletes one). Every other
  // form still gets, and applies, the whole page.
  function formSections(f) {
    // Signing out deletes a provider's keys (GH_TOKEN) and starting WhatsApp
    // stores its phone number, so a card's own form keeps the secrets too.
    if (f.closest("#connect-list")) {
      return ["msg-slot", "restart-banner", "connect-list", "secrets-list"];
    }
    if (f.closest("#secret-editor, #secrets-list")) {
      return ["msg-slot", "restart-banner", "secrets-list", "connect-list"];
    }
    return null;
  }
  // Disable the form's submit buttons until its answer is in, and show a
  // button's data-busy-label meanwhile. Returns the function that undoes
  // it. The form is often replaced by the answer; undoing a detached form
  // is harmless.
  function markBusy(f, submitter) {
    var buttons = Array.prototype.slice.call(f.querySelectorAll(
      '[type="submit"], [data-kv-add]'));
    var label = submitter && submitter.getAttribute("data-busy-label");
    var text = submitter ? submitter.textContent : "";
    f.setAttribute("aria-busy", "true");
    buttons.forEach(function (b) { b.disabled = true; });
    if (label) { submitter.textContent = label; }
    return function () {
      f.removeAttribute("aria-busy");
      buttons.forEach(function (b) { b.disabled = false; });
      if (label) { submitter.textContent = text; }
    };
  }

  document.addEventListener("submit", function (e) {
    var f = e.target;
    if (e.defaultPrevented || !f || (f.method || "").toLowerCase() !== "post") { return; }
    // Password rotation invalidates the current cookie and cached basic
    // credentials. Let the browser follow its native 303/401 flow so it
    // can prompt for the new password; fetch() suppresses that UX.
    if (f.hasAttribute("data-native")) { return; }
    e.preventDefault();
    // One submission at a time per form. The answer can take a moment, and
    // a second press used to send the same POST again with nothing on
    // screen to say the first one was still going.
    if (f.getAttribute("aria-busy") === "true") { return; }
    var submitter = e.submitter || f.querySelector('[type="submit"]');
    var body = new URLSearchParams();
    new FormData(f).forEach(function (v, k) { body.append(k, v); });
    var sections = formSections(f);
    // Busy from the first moment: the Update branch below awaits a status
    // read before it posts, and a second submit must not slip into that gap.
    var done = markBusy(f, submitter);
    // On the workspace, adding a session should focus its new tab. The
    // name is auto-derived by the daemon, so the page only learns it
    // from the answer: a successful add redirects to ?tab=<new name>,
    // which the fetched page marks current. Snapshot the tabs first and
    // trust that selection only when it names a tab that did not exist
    // before — a FAILED add re-renders with the default tab current, and
    // must not yank the user off the tab they were on.
    var tabsBefore =
      (f.getAttribute("action") || "").endsWith("/sessions/add") && tabBar()
        ? tabNames() : null;
    var wasActive = wsActive();
    var poll = f.getAttribute("data-poll");
    var statusUrl = f.getAttribute("data-status");

    function afterPost(t) {
      if (t === null) { return; }   // post() already navigated us away
      // profiles-list AND profile-picker: saving a profile changes both
      // the panel that lists it and the <select> in the row above, and the
      // picker is inside the add-session form rather than in any list, so
      // it has an id of its own to be swapped by. Without them a profile
      // created here stayed invisible until a full reload — and the picker
      // could not offer the profile the operator had just made.
      var doc = parseHTML(t);
      settleDrafts(f, doc);
      applyDoc(doc, sections ||
        ["msg-slot", "restart-banner", "secrets-list", "sessions-list", "profiles-list",
         "profile-picker", "webhook-endpoint", "webhooks-list",
         "connect-list", "tab-bar"]);
      var ed = f.closest(".editor");
      if (ed) {
        var creatingAutomation = ed.matches("#watch-editor, #email-editor");
        // Rejections include webhook_invalid redirects and email HTTP 400s.
        // A positive save banner is required before discarding either draft.
        var creatingProfile = ed.id === "profile-editor";
        var msg = doc.querySelector("#msg-slot .msg");
        var saved = msg && (msg.dataset.kind === "ok" ||
          (creatingProfile && msg.dataset.kind === "warn" &&
           msg.textContent.indexOf("Profile saved, with a warning:") !== -1));
        if ((!creatingAutomation && !creatingProfile) || saved) {
          f.reset();
          f.querySelectorAll("[data-kv-staged]").forEach(function (li) { li.remove(); });
          f.querySelectorAll("[data-kv-list]").forEach(function (ul) { ul.hidden = true; });
          ed.hidden = true;
        }
      }
      syncEditors();
      var added = wsActive();   // the tab the fetched page marks current
      connectPoll();
      if (tabsBefore && added && tabsBefore.indexOf(added) < 0) { wsSelect(added, true); }
      else if (wasActive && tabEl(wasActive)) { wsSelect(wasActive, false); }
      wsSync();
    }
    // Same redirect hazard fetchPage() guards against (issue #579) — see
    // settleRedirect()'s comment. Closing the workspace's last tab is the
    // case that bites here: do_GET's TERM_BASE branch 303s /<user>/ on to
    // the settings page once zero sessions remain.
    function post() {
      var here = window.location.pathname;
      return settleRedirect(
        fetch(f.getAttribute("action"),
              { method: "POST", body: body, headers: sectionHeaders(sections) }),
        here).then(function (t) { done(); return t; },
                   function (err) { done(); throw err; });
    }

    // The two Danger-zone actions get a long-polled progress line;
    // everything else keeps the brief session-state poll.
    if (poll === "update" && statusUrl) {
      // Snapshot the run's start time + rev BEFORE triggering, so the
      // watcher can distinguish the new run from any earlier one.
      fetchStatus(statusUrl).then(function (s0) {
        var baseline = (s0 && s0.update && typeof s0.update.since === "number")
          ? s0.update.since : 0;
        var rev0 = s0 ? s0.rev : null;
        post().then(function (t) { afterPost(t); watchUpdate(statusUrl, baseline, rev0); });
      });
      return;
    }
    if (poll === "restart" && statusUrl) {
      post().then(function (t) { afterPost(t); watchRestart(statusUrl); });
      return;
    }
    if (poll === "reboot" && statusUrl) {
      // Do NOT hang the watcher off the response: the daemon answers
      // before it triggers the shutdown, but that answer travels while
      // systemd is already stopping units, so it can be lost. Whichever
      // comes first — the response or a short timer — starts the watch,
      // and the rejection path counts as an answer for the same reason.
      var started = false;
      var begin = function () {
        if (started) { return; }
        started = true;
        watchReboot(statusUrl);
      };
      post().then(begin, begin);
      window.setTimeout(begin, 1500);
      return;
    }
    post().then(function (t) { afterPost(t); startPolling(8); });
  });

  // Working-directory autocomplete (issue #131). The add-session cwd
  // field browses the filesystem one level at a time: the daemon lists
  // the children of whatever directory the text names so far (up to
  // the last "/"), and the client filters those by the trailing
  // fragment. Picking an entry appends "<name>/" and re-fetches, so
  // the next level appears — like tab-completing a path. Everything is
  // event-delegated so it survives the DOM swaps applyDoc() does; each
  // input carries its own tiny state on the element.
  //
  // Two fields use it now (issue #493). They share the markup, the CSS,
  // the popup, the keyboard handling and the mouse handling; they differ
  // only in where the entries come from and what picking one means, so
  // exactly three functions branch and nothing else knows there are two.
  // The model field came here from a <datalist>, which the browser draws
  // ITSELF: no palette of ours reaches inside that popup, and on a real
  // browser it arrived as near-black text on a dark ground. A popup the
  // page owns cannot have that problem.
  function acKind(el) {
    if (!el || !el.hasAttribute) { return ""; }
    if (el.hasAttribute("data-dir-input")) { return "dir"; }
    if (el.hasAttribute("data-model-input")) { return "model"; }
    return "";
  }
  function acList(input) {
    var combo = input.closest ? input.closest(".combo") : null;
    return combo ? combo.querySelector(".ac") : null;
  }
  // Which assistant this row names right now. Read when the popup opens
  // rather than mirrored onto the input, so a picker the operator changed
  // and has not saved is still the one that decides - and there is no
  // attribute left to go stale behind a form.reset() or a morph.
  function acHarness(input) {
    var row = input.closest ? input.closest(".profile-row") : null;
    var sel = row ? row.querySelector("select[name=HARNESS]") : null;
    return sel ? sel.value : "";
  }
  function acModelHints(harness) {
    var el = document.getElementById("model-hints");
    if (!el || !harness) { return []; }
    try {
      var all = JSON.parse(el.textContent);
      return (all && all[harness]) || [];
    } catch (err) { return []; }
  }
  function acFrag(input) {
    if (acKind(input) !== "model") { return acSplit(input.value).frag; }
    // A model field filters only on what was TYPED since it opened. An
    // existing profile's row opens on its saved model, and filtering by
    // that showed the one name already in the field - or nothing at all
    // for a full ID that no alias starts with - so editing a profile never
    // offered the list that adding one did.
    var st = input._dir;
    return st && st.typed ? input.value : "";
  }
  function acSplit(v) {
    // Directory portion (browsed) and trailing fragment (filter).
    var slash = v.lastIndexOf("/");
    if (slash < 0) { return { dir: "~", frag: v === "~" ? "" : v }; }
    return { dir: v.slice(0, slash) || "/", frag: v.slice(slash + 1) };
  }
  function acJoin(dir, name) {
    return (dir === "/" ? "/" : dir + "/") + name;
  }
  function acClose(input) {
    var ul = acList(input);
    if (ul) { ul.hidden = true; ul.innerHTML = ""; }
    var st = input._dir;
    if (st) { st.active = -1; st.typed = false; }
  }
  function acRender(input) {
    var ul = acList(input);
    var st = input._dir;
    if (!ul || !st) { return; }
    var model = acKind(input) === "model";
    var frag = acFrag(input).toLowerCase();
    var matches = st.entries.filter(function (n) {
      return n.toLowerCase().indexOf(frag) === 0;
    });
    ul.innerHTML = "";
    st.active = -1;
    if (!st.entries.length) {
      // A directory with no children is worth saying; an assistant with
      // no suggestions is not - the field is free text either way, and an
      // empty popup over it would be noise, not information.
      if (model) { ul.hidden = true; return; }
      var e = document.createElement("li");
      e.className = "empty";
      e.textContent = "No subfolders here";
      ul.appendChild(e);
      ul.hidden = false;
      return;
    }
    if (!matches.length) { ul.hidden = true; return; }
    matches.slice(0, 200).forEach(function (name) {
      var li = document.createElement("li");
      li.setAttribute("role", "option");
      li.setAttribute("data-name", name);
      li.textContent = model ? name : name + "/";
      ul.appendChild(li);
    });
    ul.hidden = false;
  }
  function acFetch(input) {
    var st = input._dir || (input._dir = { dir: null, entries: [], active: -1, seq: 0 });
    if (acKind(input) === "model") {
      // No request to make: the daemon already put every harness's list on
      // the page. Re-read rather than cache it, because a save re-renders
      // that blob along with the rows it sits among.
      st.entries = acModelHints(acHarness(input));
      acRender(input);
      return;
    }
    var dir = acSplit(input.value).dir;
    if (dir === st.dir) { acRender(input); return; }
    var base = input.getAttribute("data-dir-base") || "";
    var my = ++st.seq;
    fetch(base + "/sessions/dirs?path=" + encodeURIComponent(dir), {
      headers: { "Accept": "application/json" }
    })
      .then(function (r) { return r.json(); })
      .then(function (res) {
        if (my !== st.seq) { return; } // a newer keystroke won
        st.dir = dir;
        st.entries = (res && res.dirs) || [];
        acRender(input);
      })
      .catch(function () { acClose(input); });
  }
  function acItems(input) {
    var ul = acList(input);
    return ul ? [].slice.call(ul.querySelectorAll("li[data-name]")) : [];
  }
  function acHighlight(input, idx) {
    var items = acItems(input);
    var st = input._dir;
    if (!items.length || !st) { return; }
    if (idx < 0) { idx = items.length - 1; }
    if (idx >= items.length) { idx = 0; }
    items.forEach(function (li, i) {
      if (i === idx) { li.setAttribute("aria-selected", "true"); li.scrollIntoView({ block: "nearest" }); }
      else { li.removeAttribute("aria-selected"); }
    });
    st.active = idx;
  }
  function acApply(input, li) {
    var name = li.getAttribute("data-name");
    if (acKind(input) === "model") {
      // A model name is the whole value, so picking one finishes the job -
      // there is no next level to reveal, and leaving the popup open over
      // a field that now reads exactly what was clicked is just in the way.
      input.value = name;
      input.focus();
      acClose(input);
      return;
    }
    var dir = acSplit(input.value).dir;
    input.value = acJoin(dir, name) + "/";
    input.focus();
    acFetch(input); // reveal the next level
  }
  var acTimer = null;
  document.addEventListener("input", function (e) {
    var input = e.target;
    if (!acKind(input)) { return; }
    (input._dir || (input._dir = { dir: null, entries: [], active: -1, seq: 0 })).typed = true;
    if (acTimer) { window.clearTimeout(acTimer); }
    acTimer = window.setTimeout(function () { acTimer = null; acFetch(input); }, 120);
  });
  document.addEventListener("focusin", function (e) {
    var input = e.target;
    if (!acKind(input)) { return; }
    // A close still pending from a previous visit would fire into this
    // one and wipe its typed state, so refocusing cancels it.
    if (input._dir && input._dir.closeTimer) {
      window.clearTimeout(input._dir.closeTimer);
      input._dir.closeTimer = null;
    }
    // The directory field starts on the untouched default "~": select it
    // so the first keystroke replaces it instead of appending, which is
    // what produced an invalid "~docu" (issue #308). A model field has no
    // such default - it starts empty, or on what the profile already says,
    // and selecting THAT would throw the value away on a stray focus.
    if (acKind(input) === "dir" && input.value === "~") { input.select(); }
    if (input._dir) { input._dir.typed = false; }
    acFetch(input);
  });
  document.addEventListener("focusout", function (e) {
    var input = e.target;
    if (!acKind(input)) { return; }
    // Delay so a mousedown-selected item still registers its click.
    var st = input._dir || (input._dir = { dir: null, entries: [], active: -1, seq: 0 });
    if (st.closeTimer) { window.clearTimeout(st.closeTimer); }
    st.closeTimer = window.setTimeout(function () {
      st.closeTimer = null;
      acClose(input);
    }, 150);
  });
  document.addEventListener("keydown", function (e) {
    var input = e.target;
    if (!acKind(input)) { return; }
    var ul = acList(input);
    var open = ul && !ul.hidden;
    var st = input._dir;
    if (e.key === "ArrowDown") { e.preventDefault(); if (open) { acHighlight(input, (st ? st.active : -1) + 1); } else { acFetch(input); } }
    else if (e.key === "ArrowUp") { if (open) { e.preventDefault(); acHighlight(input, (st ? st.active : 0) - 1); } }
    else if (e.key === "Enter") {
      var items = acItems(input);
      if (open && st && st.active >= 0 && items[st.active]) {
        e.preventDefault(); // accept the suggestion, don't submit yet
        acApply(input, items[st.active]);
      }
    } else if (e.key === "Escape") { if (open) { e.preventDefault(); acClose(input); } }
  });
  document.addEventListener("mousedown", function (e) {
    var li = e.target && e.target.closest ? e.target.closest(".ac li[data-name]") : null;
    if (!li) { return; }
    e.preventDefault(); // keep focus on the input (no focusout close)
    var combo = li.closest(".combo");
    var input = combo
      ? combo.querySelector("[data-dir-input],[data-model-input]") : null;
    if (input) { acApply(input, li); }
  });

  checkForUpdate();
  resourceUsage();
  liveUpdates();
  connectPoll();
  // Land in the terminal: focus the server-selected tab's pane.
  if (wsActive()) { wsSelect(wsActive(), true); }
  // The grid's shape depends on the box it has, so it is re-picked whenever
  // that box changes: a window resize, a phone turning, a banner above the
  // panes being dismissed.
  wsTile();
  var panesEl = document.getElementById("panes");
  if (panesEl && window.ResizeObserver) {
    new ResizeObserver(function () { wsTile(); }).observe(panesEl);
  } else {
    window.addEventListener("resize", wsTile);
  }
  // Still armed for the moment before the feed reports itself open; it
  // no-ops from then on.
  startPolling(8);
  // Passkeys for signing in to this box (issue #999). The list is rendered
  // by the server; this runs the WebAuthn ceremonies and reloads.
  (function () {
    var section = document.getElementById("passkey-section");
    if (!section) { return; }
    var base = section.getAttribute("data-passkey-base");
    var status = document.getElementById("passkey-status");
    function say(text) { if (status) { status.textContent = text; } }
    function b64u(buf) {
      var bytes = new Uint8Array(buf), text = "";
      for (var i = 0; i < bytes.length; i++) { text += String.fromCharCode(bytes[i]); }
      return btoa(text).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
    }
    function unb64u(text) {
      var pad = text.replace(/-/g, "+").replace(/_/g, "/");
      while (pad.length % 4) { pad += "="; }
      var raw = atob(pad), out = new Uint8Array(raw.length);
      for (var i = 0; i < raw.length; i++) { out[i] = raw.charCodeAt(i); }
      return out;
    }
    function post(path, body) {
      return fetch(base + path, {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body || {})
      }).then(function (r) { return r.json().catch(function () { return { ok: false, reason: "unreadable response" }; }); });
    }
    var ipHost = /^\d{1,3}(\.\d{1,3}){3}$/.test(location.hostname) || location.hostname.indexOf(":") !== -1;
    var ipHint = document.getElementById("passkey-ip-hint");
    if (ipHint && ipHost) { ipHint.hidden = false; }
    // The hint's link jumps to Maintenance -> Custom domain and puts the
    // cursor in the name box. A fold around it (if the page ever has one)
    // is opened first, or the scroll would land on nothing.
    section.addEventListener("click", function (event) {
      var link = event.target.closest("[data-domain-link]");
      if (!link) { return; }
      var input = document.getElementById("custom-domain-name");
      if (!input) { return; }   // not on this page: let the plain anchor act
      event.preventDefault();
      for (var fold = input.closest("details"); fold; fold = fold.parentElement && fold.parentElement.closest("details")) {
        fold.open = true;
      }
      var row = document.getElementById("custom-domain") || input;
      row.scrollIntoView({ behavior: "smooth", block: "center" });
      input.focus({ preventScroll: true });
      if (history.replaceState) { history.replaceState(null, "", "#custom-domain"); }
    });
    var add = section.querySelector("[data-passkey-add]");
    if (add && window.PublicKeyCredential && navigator.credentials &&
        credSupported() && !ipHost) { add.hidden = false; }
    function credSupported() {
      return typeof AuthenticatorAttestationResponse !== "undefined" &&
        typeof AuthenticatorAttestationResponse.prototype.getPublicKey === "function";
    }
    // Safari (iPhone) only lets navigator.credentials.create() run in the
    // tap that asked for it: a window.prompt() and a fetch() in front of it
    // used up that tap, the system sheet never opened, and the page said "No
    // passkey was added." So the options are fetched BEFORE the tap (the
    // challenge lives PASSKEY_CHALLENGE_TTL = 300 s: a tap is accepted up to
    // 150 s after the fetch, which leaves the 120 s device timeout and the
    // /add call inside the lifetime) and create() is the first thing the tap
    // does. No name prompt follows: it would have no time limit. The label is
    // the date, as the box shows it next to each passkey.
    var prepared = null;
    var preparing = false;
    var prepareError = "";
    function prepare() {
      if (preparing) { return; }
      preparing = true;
      void post("/options", { label: "Passkey" }).then(function (options) {
        prepared = options.ok ? { options: options, at: Date.now() } : null;
        prepareError = options.ok ? "" : (options.reason || "unavailable");
      }).catch(function () { prepared = null; prepareError = "the box did not answer"; }).then(function () { preparing = false; });
    }
    if (add && !add.hidden) {
      prepare();
      setInterval(function () {
        if (!prepared || Date.now() - prepared.at > 100000) { prepare(); }
      }, 30000);
    }
    if (add) {
      add.addEventListener("click", function () {
        var ready = prepared && Date.now() - prepared.at < 150000 ? prepared.options : null;
        if (!ready) {
          prepared = null;
          prepare();
          say(prepareError ? "Could not add the passkey: " + prepareError :
            "Getting ready. Tap Add passkey again in a moment.");
          return;
        }
        prepared = null;   // a challenge is single-use
        say("Follow your device's prompt...");
        var created;
        try {
          created = navigator.credentials.create({ publicKey: {
            rp: { id: ready.rp_id, name: "Agent Box" },
            user: { id: unb64u(ready.user), name: ready.name + "@" + ready.rp_id, displayName: ready.name },
            challenge: unb64u(ready.challenge),
            pubKeyCredParams: [{ type: "public-key", alg: -7 }],
            excludeCredentials: ready.exclude.map(function (id) { return { type: "public-key", id: unb64u(id) }; }),
            authenticatorSelection: { residentKey: "required", requireResidentKey: true, userVerification: "required" },
            attestation: "none", timeout: 120000
          } });
        } catch (error) { created = Promise.reject(error); }
        created.then(function (cred) {
          var label = "Passkey " + new Date().toISOString().slice(0, 10);
          var r = cred.response;
          return post("/add", {
            id: b64u(cred.rawId), clientDataJSON: b64u(r.clientDataJSON),
            authenticatorData: b64u(r.getAuthenticatorData()), spki: b64u(r.getPublicKey()),
            alg: r.getPublicKeyAlgorithm(), label: label
          });
        }).then(function (reply) {
          if (!reply.ok) { throw new Error(reply.reason || "refused"); }
          say("Passkey added.");
          location.reload();
        }).catch(function (error) {
          prepare();
          say(error && error.name === "NotAllowedError" ? "No passkey was added." :
            "Could not add the passkey: " + (error && error.message || "failed"));
        });
      });
    }
    section.addEventListener("click", function (event) {
      var remove = event.target.closest("[data-passkey-remove]");
      if (remove) {
        if (!window.confirm("Remove this passkey? Devices signed in with it are signed out.")) { return; }
        post("/remove", { id: remove.getAttribute("data-passkey-remove") }).then(function (reply) {
          if (reply.ok || reply.removed) { location.reload(); } else { say("Could not remove it: " + (reply.reason || "failed")); }
        }).catch(function () { say("Could not remove it: the box did not answer."); });
      }
      if (event.target.closest("[data-passkey-signout]")) {
        post("/signout").then(function (reply) {
          if (reply.ok === false) { say("Could not sign out: " + (reply.reason || "failed")); return; }
          location.href = reply.next || "/";
        })
          .catch(function () { say("Could not sign out: the box did not answer."); });
      }
    });
  })();
  // Cloud access (box OIDC issuer): when a job asks for a cloud token and no
  // approval window is open, the box's secret broker holds a request that this
  // tab shows as a prompt. The passkey tap is verified by the broker, not here.
  (function () {
    if (!(window.PublicKeyCredential && navigator.credentials)) { return; }
    function b64u(buf) {
      var bytes = new Uint8Array(buf), text = "";
      for (var i = 0; i < bytes.length; i++) { text += String.fromCharCode(bytes[i]); }
      return btoa(text).replace(/\+/g, "-").replace(/\//g, "_").replace(/={1,2}$/, "");
    }
    function unb64u(text) {
      var pad = text.replace(/-/g, "+").replace(/_/g, "/");
      while (pad.length % 4) { pad += "="; }
      var raw = atob(pad), out = new Uint8Array(raw.length);
      for (var i = 0; i < raw.length; i++) { out[i] = raw.charCodeAt(i); }
      return out;
    }
    function base() {
      var meta = document.querySelector('meta[name="agent-box-oidc"]');
      return meta ? meta.getAttribute("content") : "";
    }
    var active = null, answered = {}, dismissed = {}, polling = false, enabled = true, nextDisabledCheck = 0;
    function post(path, body) {
      return fetch(base() + path, {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify(body)
      }).then(function (r) { return r.json().catch(function () { return { ok: false }; }); });
    }
    function prompt(request) {
      var me = { abort: new AbortController() };
      active = me;
      var bar = document.createElement("div");
      bar.id = "oidc-prompt";
      bar.setAttribute("role", "alertdialog");
      bar.setAttribute("aria-label", "Cloud access request");
      bar.style.cssText = "position:fixed;left:16px;right:16px;bottom:16px;z-index:1000;padding:12px 16px;border:1px solid #30363d;border-radius:8px;background:#161b22;color:#e6edf3";
      var text = document.createElement("span");
      var minutes = request.windowSeconds ? Math.round(request.windowSeconds / 60) + " minutes" : "one use";
      text.textContent = "Approve cloud access: " + request.target + " for profile " + request.profile +
        " (" + minutes + "). Verify with your passkey. ";
      var deny = document.createElement("button");
      deny.type = "button"; deny.className = "btn"; deny.textContent = "Deny";
      bar.appendChild(text); bar.appendChild(deny);
      document.body.appendChild(bar);
      var timer;
      var release = function () { clearTimeout(timer); bar.remove(); if (active === me) { active = null; } };
      var done = function () { answered[request.id] = true; release(); };
      timer = setTimeout(function () { me.abort.abort(); done(); },
        Math.max(1, request.expiresIn || 60) * 1000);
      deny.addEventListener("click", function () {
        me.abort.abort();
        // Only a denial the broker accepted ends the request; if it did not
        // arrive, the request stays eligible and shows again on the next poll.
        post("/deny", { id: request.id }).then(function (reply) {
          if (reply && reply.ok) { done(); } else { release(); }
        }, release);
      });
      navigator.credentials.get({ signal: me.abort.signal, publicKey: {
        challenge: unb64u(request.challenge), rpId: location.hostname,
        allowCredentials: (request.credentials || []).filter(function (c) {
          return c.rp_id === location.hostname;
        }).map(function (c) { return { type: "public-key", id: unb64u(c.id) }; }),
        userVerification: "required"
      } }).then(function (assertion) {
        return post("/answer", {
          id: request.id, credentialId: b64u(assertion.rawId),
          authenticator_data: b64u(assertion.response.authenticatorData),
          client_data_json: b64u(assertion.response.clientDataJSON),
          signature: b64u(assertion.response.signature)
        }).then(function (reply) {
          // A refused tap leaves the request pending: show it again on the next poll.
          if (reply.ok) { done(); } else { release(); }
        }, release);   // a network failure releases the prompt, not "answered"
      }, function () {
        // Cancelled or no matching passkey on this host: leave it pending so
        // another device can answer (the broker expires it by itself), but do
        // not show it again here, or it would starve every later request.
        dismissed[request.id] = true;
        release();
      });
    }
    function poll() {
      if (active || polling) { return; }
      // "enabled: false" also means the broker was briefly unreachable, so it
      // only slows the poll down; it never stops it for the life of the page.
      if (!enabled && Date.now() < nextDisabledCheck) { return; }
      polling = true;
      fetch(base() + "/pending", { credentials: "same-origin" })
        .then(function (r) { return r.json(); })
        .then(function (reply) {
          try {
            enabled = reply.enabled !== false;
            if (!enabled) { nextDisabledCheck = Date.now() + 30000; }
            var fresh = (reply.pending || []).filter(function (item) {
              return !answered[item.id] && !dismissed[item.id];
            });
            if (fresh.length && !active) { prompt(fresh[0]); }
          } finally { polling = false; }
        }, function () { polling = false; });
    }
    if (base()) { setInterval(poll, 3000); poll(); }
  })();
  // Security keys (issue #1117): enrollment, removal, and the touch prompt
  // for SSH sign requests that the box's ssh-agent hands to this tab.
  (function () {
    var section = function () { return document.getElementById("sk-section"); };
    var supported = !!(window.PublicKeyCredential && navigator.credentials);
    function b64u(buf) {
      var bytes = new Uint8Array(buf), text = "";
      for (var i = 0; i < bytes.length; i++) { text += String.fromCharCode(bytes[i]); }
      return btoa(text).replace(/\+/g, "-").replace(/\//g, "_").replace(/={1,2}$/, "");
    }
    function unb64u(text) {
      var pad = text.replace(/-/g, "+").replace(/_/g, "/");
      while (pad.length % 4) { pad += "="; }
      var raw = atob(pad), out = new Uint8Array(raw.length);
      for (var i = 0; i < raw.length; i++) { out[i] = raw.charCodeAt(i); }
      return out;
    }
    // The agent's address comes from the page head, not from the settings
    // card, so the touch prompt also works on the workspace page, where the
    // person is when an SSH session asks for it.
    function base() {
      var meta = document.querySelector('meta[name="agent-box-sk"]');
      return meta ? meta.getAttribute("content") : "";
    }
    var hasKeys = false;
    function post(path, body) {
      return fetch(base() + path, {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body)
      }).then(function (r) { return r.json().catch(function () { return { ok: false, reason: "unreadable response" }; }); });
    }
    function say(text) {
      var el = document.getElementById("sk-status");
      if (el) { el.textContent = text; }
    }
    // WebAuthn needs a domain name as the relying-party id: an IP literal
    // makes create() throw SecurityError, so enrollment is not offered there.
    function hostIsIp() {
      return /^\d{1,3}(\.\d{1,3}){3}$/.test(location.hostname) || location.hostname.indexOf(":") !== -1;
    }
    function enroll() {
      var label = window.prompt("Name for this security key", "security key");
      label = label ? label.trim() : "";
      if (!label) { return; }
      say("Touch your security key...");
      navigator.credentials.create({ publicKey: {
        rp: { id: location.hostname, name: "Agent Box" },
        user: { id: crypto.getRandomValues(new Uint8Array(16)), name: label, displayName: label },
        challenge: crypto.getRandomValues(new Uint8Array(32)),
        pubKeyCredParams: [{ type: "public-key", alg: -7 }],
        authenticatorSelection: { residentKey: "preferred", userVerification: "preferred" },
        attestation: "none"
      } }).then(function (cred) {
        return post("/enroll", {
          credential_id: b64u(cred.rawId),
          spki: b64u(cred.response.getPublicKey()),
          rp_id: location.hostname, label: label
        });
      }).then(function (reply) {
        if (reply.ok) { void refresh(); say("Security key added."); } else { say("Could not add the key: " + (reply.reason || "failed")); }
      }, function () { say("The key was not added."); });
    }
    document.addEventListener("click", function (event) {
      var target = event.target.closest ? event.target.closest("[data-sk-enroll],[data-sk-delete]") : null;
      if (!target || !section()) { return; }
      if (target.hasAttribute("data-sk-enroll")) { enroll(); return; }
      if (window.confirm("Remove this security key?")) {
        post("/delete", { id: target.getAttribute("data-sk-delete") }).then(function (reply) {
          if (reply.ok) { void refresh(); } else { say("Could not remove the key."); }
        }, function () { say("Could not remove the key."); });
      }
    });
    // At most one prompt at a time. Each prompt owns a token, so a late
    // WebAuthn or fetch callback from an earlier prompt cannot clear the
    // busy state of the one now showing. Answered ids are remembered so a
    // delayed /pending response cannot reopen a request that was handled.
    var active = null;
    var answered = {};
    var polling = false;
    function prompt(request) {
      var me = { abort: new AbortController() };
      active = me;
      var bar = document.createElement("div");
      bar.id = "sk-prompt";
      bar.setAttribute("role", "alertdialog");
      bar.setAttribute("aria-label", "SSH security-key request");
      bar.setAttribute("aria-describedby", "sk-prompt-text");
      bar.style.cssText = "position:fixed;left:16px;right:16px;bottom:16px;z-index:1000;padding:12px 16px;border:1px solid #30363d;border-radius:8px;background:#161b22;color:#e6edf3";
      var text = document.createElement("span");
      text.id = "sk-prompt-text";
      // The host key is whatever the ssh client reported; the agent cannot
      // verify it, so it is labelled and never presented as the destination.
      text.textContent = "Touch your security key to SSH as " + request.user +
        (request.host_fingerprint ? " (host key reported by the client: " + request.host_fingerprint + ")" : "") + ". ";
      var deny = document.createElement("button");
      deny.type = "button"; deny.className = "btn"; deny.textContent = "Deny";
      bar.appendChild(text); bar.appendChild(deny);
      document.body.appendChild(bar);
      var release = function () {
        clearTimeout(timer);
        bar.remove();
        if (active === me) { active = null; }
      };
      // Handled for good: the agent gave a definitive answer, or its
      // deadline passed. The request is never shown again.
      var done = function () {
        answered[request.id] = true;
        release();
      };
      // Delivery is uncertain (the daemon could not reach the agent, or
      // its reply could not be read): drop the prompt but leave the request
      // eligible, so the next poll shows it again while the agent waits.
      var undelivered = function () {
        say("Could not reach the agent; check the settings service.");
        release();
      };
      // One path for every answer, so a denial that fails to arrive is
      // treated like an assertion that fails to arrive.
      var deliver = function (body) {
        return post("/answer", body).then(function (reply) {
          if (!reply.ok && (reply.reason === "agent unavailable" || reply.reason === "unreadable response")) {
            undelivered();
            return;
          }
          if (!reply.ok) { say("The agent did not accept the answer; the request may have expired."); }
          done();
        }, undelivered);
      };
      // The agent stops waiting at its own deadline, and the ceremony would
      // otherwise stay open and block every later prompt.
      var timer = setTimeout(function () {
        me.abort.abort();
        done();
      }, Math.max(1, request.expires_in || 60) * 1000);
      deny.addEventListener("click", function () {
        me.abort.abort();
        void deliver({ id: request.id, deny: true });
      });
      navigator.credentials.get({ signal: me.abort.signal, publicKey: {
        challenge: unb64u(request.challenge), rpId: request.rp_id,
        allowCredentials: [{ type: "public-key", id: unb64u(request.credential_id) }],
        userVerification: "discouraged"
      } }).then(function (assertion) {
        return deliver({
          id: request.id,
          authenticator_data: b64u(assertion.response.authenticatorData),
          client_data_json: b64u(assertion.response.clientDataJSON),
          signature: b64u(assertion.response.signature)
        });
      }, function () {
        // The ceremony itself failed or was cancelled (a Deny or the
        // deadline already aborted it and handled the request).
        if (me.abort.signal.aborted) { return; }
        return deliver({ id: request.id, deny: true });
      });
    }
    function poll() {
      // Only a person with an enrolled key can be asked for a touch, and
      // each request reaches the agent, so nobody else polls it at all.
      if (!supported || !hasKeys || active || polling) { return; }
      polling = true;
      fetch(base() + "/pending", { credentials: "same-origin" })
        .then(function (r) { return r.json(); })
        .then(function (reply) {
          try {
            var fresh = (reply.pending || []).filter(function (item) { return !answered[item.id]; });
            if (fresh.length && !active) { prompt(fresh[0]); }
          } finally { polling = false; }
        }, function () { polling = false; });
    }
    // One read of the key list, after the page loads and after every change.
    // The card is drawn hidden for everyone; it appears only when the agent
    // answers, so a box without the feature shows nothing. Reading from the
    // browser (and not while rendering the page) keeps the settings page from
    // starting the agent each time it is drawn.
    // Replies can arrive out of order, so only the newest lookup may change
    // state; an older one (for example from before an enrollment) is dropped.
    var generation = 0;
    function refresh() {
      var mine = ++generation;
      return fetch(base() + "/keys", { credentials: "same-origin" })
        .then(function (r) { return r.json(); })
        .then(function (reply) {
          if (mine !== generation) { return; }
          if (!reply.ok) {
            // The agent was not reachable: same recovery as a failed request.
            hasKeys = false;
            var gone = section();
            if (gone) { gone.hidden = true; }
            retryRefresh();
            return;
          }
          var el = section();
          var keys = reply.keys || [];
          hasKeys = keys.length > 0;
          if (!el) { return; }
          el.hidden = false;
          var rows = document.getElementById("sk-rows");
          if (!rows) { return; }
          while (rows.firstChild) { rows.removeChild(rows.firstChild); }
          if (!keys.length) {
            var none = document.createElement("li");
            var note = document.createElement("span");
            note.className = "note";
            note.textContent = "No security keys yet.";
            none.appendChild(note);
            rows.appendChild(none);
          }
          keys.forEach(function (key) {
            var item = document.createElement("li");
            var cell = document.createElement("span");
            cell.className = "dz";
            var name = document.createElement("strong");
            name.textContent = key.label;
            var host = document.createElement("span");
            host.className = "note";
            host.textContent = key.rp_id;
            var line = document.createElement("textarea");
            line.readOnly = true;
            line.rows = 2;
            line.className = "sk-line";
            line.setAttribute("aria-label", "authorized_keys line for " + key.label);
            line.value = key.authorized_key;
            cell.appendChild(name); cell.appendChild(host); cell.appendChild(line);
            var remove = document.createElement("button");
            remove.type = "button";
            remove.className = "icon idanger";
            remove.setAttribute("data-sk-delete", key.id);
            remove.setAttribute("aria-label", "Remove");
            remove.title = "Remove " + key.label;
            // Same trash glyph as ICON_TRASH in settings-daemon.py.
            remove.innerHTML = '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M11 1.75V3h2.25a.75.75 0 0 1 0 1.5H2.75a.75.75 0 0 1 0-1.5H5V1.75C5 .784 5.784 0 6.75 0h2.5C10.216 0 11 .784 11 1.75ZM4.496 6.675l.66 6.6a.25.25 0 0 0 .249.225h5.19a.25.25 0 0 0 .249-.225l.66-6.6a.75.75 0 0 1 1.492.149l-.66 6.6A1.748 1.748 0 0 1 10.595 15h-5.19a1.75 1.75 0 0 1-1.741-1.575l-.66-6.6a.75.75 0 1 1 1.492-.15ZM6.5 1.75V3h3V1.75a.25.25 0 0 0-.25-.25h-2.5a.25.25 0 0 0-.25.25Z"/></svg>';
            item.appendChild(cell); item.appendChild(remove);
            rows.appendChild(item);
          });
        }, function () {
          if (mine !== generation) { return; }
          hasKeys = false;
          retryRefresh();
        });
    }
    // Key discovery must recover without a reload: the first lookup can fail,
    // and a key can be added in another tab. A failed lookup is retried a few
    // times with growing delays; after that, and for a no-key user, the list
    // is read again when this tab regains focus (never on a timer, because
    // each read starts the agent). Pending-request polling stays off until a
    // key is known.
    var retries = 0;
    function retryRefresh() {
      if (retries >= 3) { return; }
      var delay = [5000, 15000, 45000][retries++];
      setTimeout(function () { void refresh(); }, delay);
    }
    var lastFocusRefresh = 0;
    function refreshOnFocus() {
      if (hasKeys || !base() || document.visibilityState === "hidden") { return; }
      var now = Date.now();
      if (now - lastFocusRefresh < 10000) { return; }
      lastFocusRefresh = now;
      void refresh();
    }
    window.addEventListener("focus", refreshOnFocus);
    document.addEventListener("visibilitychange", refreshOnFocus);
    function init() {
      var el = section();
      if (el) {
        var add = el.querySelector("[data-sk-enroll]");
        if (add && supported && !hostIsIp()) { add.hidden = false; }
        // Said whether or not WebAuthn is available: on plain HTTP at an IP
        // address it is not, and the reason is still the address.
        if (add && hostIsIp()) {
          say("Adding a security key needs this box to be opened by a DNS name, not an IP address. Point a name at this box under Maintenance → Custom domain, then open the box at that name.");
        }
      }
      if (base() && !loaded) { loaded = true; void refresh(); }
    }
    var loaded = false;
    init();
    document.addEventListener("DOMContentLoaded", init);
    setInterval(poll, 2000);
  })();

  // Keep a half-typed draft across a full page load (issue #1161). Keys carry
  // the settings base path, so box users sharing an origin do not share drafts.
  var draftScope = "draft:" + String(location.pathname || "").replace(/\/(connect|profiles)\/.*$/, "") + ":";
  function draftStore() { try { return window.sessionStorage; } catch (e) { return null; } }
  function restoreDrafts() {
    var st = draftStore();
    if (!st) { return; }
    document.querySelectorAll("input[data-draft]").forEach(function (input) {
      var saved = st.getItem(draftScope + input.getAttribute("data-draft"));
      if (saved !== null) { input.value = saved; }
    });
  }
  // Called once a submitted form's answer has been read: a draft is spent
  // only when the server did not reject the form.
  function settleDrafts(f, doc) {
    var st = draftStore();
    if (!st || !f.querySelector || !f.querySelector("input[data-draft]")) { return; }
    var msg = doc.querySelector("#msg-slot .msg");
    if (msg && msg.dataset.kind === "error") { return; }
    f.querySelectorAll("input[data-draft]").forEach(function (input) {
      try { st.removeItem(draftScope + input.getAttribute("data-draft")); } catch (x) { /* private mode */ }
    });
  }
  document.addEventListener("input", function (e) {
    var input = e.target.closest ? e.target.closest("input[data-draft]") : null;
    var st = draftStore();
    if (input && st) {
      try { st.setItem(draftScope + input.getAttribute("data-draft"), input.value); } catch (x) { /* private mode */ }
    }
  });
  if (document.readyState === "loading") { document.addEventListener("DOMContentLoaded", restoreDrafts); }
  else { restoreDrafts(); }
})();
