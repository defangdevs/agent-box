// The web chat app (served at <base>/chat/ by the settings daemon).
//
// One flat conversation with this workspace, like the WhatsApp self-chat: the
// owner types, the box's message router picks the session, and the session's
// answer comes back quoting the message it answers. Tap a bubble to quote it
// in the next message; the router then continues that same session without a
// model call.
//
// State lives on the box (the chat log). This page keeps only an outbox of
// messages it has not yet seen accepted, in localStorage, so a message typed
// while offline is sent when the connection returns and is never sent twice
// (the server deduplicates on the client id).
(function () {
  "use strict";
  var root = document.getElementById("chat");
  var api = root.getAttribute("data-api");
  var list = document.getElementById("messages");
  var form = document.getElementById("composer");
  var input = document.getElementById("text");
  var quoteBar = document.getElementById("quote");
  var quoteText = document.getElementById("quote-text");
  var statusDot = document.getElementById("status");
  var notifyButton = document.getElementById("notify");
  var storeKey = "agent-box-chat:" + api;

  var epoch = "";
  var next = 0;
  var records = [];
  var quoting = null;
  var outbox = loadOutbox();
  var seenAnswers = null;   // answer ids already shown; null until first load
  var fetching = null;
  var refetch = false;

  function loadOutbox() {
    try {
      var value = JSON.parse(localStorage.getItem(storeKey + ":outbox") || "[]");
      return Array.isArray(value) ? value : [];
    } catch (e) {
      return [];
    }
  }

  function saveOutbox() {
    try {
      localStorage.setItem(storeKey + ":outbox", JSON.stringify(outbox));
    } catch (e) { /* private mode: the outbox lives in memory only */ }
  }

  function newCid() {
    var bytes = new Uint8Array(12);
    crypto.getRandomValues(bytes);
    return Array.prototype.map.call(bytes, function (b) {
      return ("0" + b.toString(16)).slice(-2);
    }).join("");
  }

  // ------------------------------------------------------------ rendering

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  // A small, safe Markdown subset for answers: fenced and inline code, bold,
  // italics, bare links and line breaks. Everything is built as DOM nodes from
  // text, never as HTML, so an answer cannot inject markup.
  function renderText(container, text) {
    var parts = String(text).split(/```/);
    parts.forEach(function (part, i) {
      if (i % 2 === 1) {
        var pre = el("pre");
        pre.appendChild(el("code", null, part.replace(/^[A-Za-z0-9_+-]*\n/, "").replace(/\n$/, "")));
        container.appendChild(pre);
      } else {
        renderInline(container, part);
      }
    });
  }

  function renderInline(container, text) {
    var pattern = /(`[^`\n]+`)|(\*\*[^*\n]+\*\*)|(https?:\/\/[^\s<>()]+[^\s<>().,;:!?'"])|(\n)/g;
    var last = 0;
    var match;
    while ((match = pattern.exec(text))) {
      if (match.index > last) container.appendChild(document.createTextNode(text.slice(last, match.index)));
      if (match[1]) {
        container.appendChild(el("code", null, match[1].slice(1, -1)));
      } else if (match[2]) {
        container.appendChild(el("strong", null, match[2].slice(2, -2)));
      } else if (match[3]) {
        var a = el("a", null, match[3]);
        a.href = match[3];
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        container.appendChild(a);
      } else {
        container.appendChild(el("br"));
      }
      last = pattern.lastIndex;
    }
    if (last < text.length) container.appendChild(document.createTextNode(text.slice(last)));
  }

  function fold() {
    var byId = {};
    var order = [];
    var answers = {};
    records.forEach(function (r) {
      if (r.t === "in" && !byId[r.id]) {
        byId[r.id] = {id: r.id, text: r.text || "", re: r.re, at: r.at, cid: r.cid,
                      state: "pending", session: null, error: null, acked: false, answers: []};
        order.push(r.id);
      } else if (r.t === "out") {
        var parent = byId[r.re];
        if (parent) {
          var answer = {id: r.id, text: r.text || "", at: r.at, re: r.re};
          parent.answers.push(answer);
          answers[r.id] = answer;
        }
      } else if (byId[r.id]) {
        var m = byId[r.id];
        if (r.t === "wait" && m.state === "pending") m.error = r.error;
        else if (r.t === "routed") { m.state = "routed"; m.session = r.session; m.error = null; }
        else if (r.t === "cancel" && m.state === "pending") m.state = "cancelled";
        else if (r.t === "ack") m.acked = true;
      }
    });
    return {byId: byId, order: order, answers: answers};
  }

  function lookup(view, id) {
    return view.byId[id] || view.answers[id] || null;
  }

  function clip(text, n) {
    // Quotes and notifications show plain text: drop the Markdown markers.
    text = String(text).replace(/```[A-Za-z0-9_+-]*/g, " ").replace(/\*\*|`/g, "").replace(/\s+/g, " ").trim();
    return text.length > n ? text.slice(0, n - 3) + "..." : text;
  }

  function quoteBlock(view, id) {
    var target = lookup(view, id);
    var block = el("button", "q");
    block.type = "button";
    block.appendChild(el("span", "qwho", target && view.answers[id] ? "Box" : "You"));
    block.appendChild(el("span", "qtext", target ? clip(target.text, 140) : "(an older message)"));
    block.addEventListener("click", function (event) {
      event.stopPropagation();
      var node = document.getElementById("m-" + id);
      if (node) {
        node.scrollIntoView({behavior: "smooth", block: "center"});
        node.classList.add("flash");
        setTimeout(function () { node.classList.remove("flash"); }, 1200);
      }
    });
    return block;
  }

  function time(at) {
    if (!at) return "";
    var d = new Date(at * 1000);
    var now = new Date();
    var hm = d.toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"});
    return d.toDateString() === now.toDateString() ? hm : d.toLocaleDateString([], {month: "short", day: "numeric"}) + " " + hm;
  }

  function ownerStatus(m) {
    if (m.state === "cancelled") return "cancelled";
    if (m.state === "pending") return m.error ? "waiting to route: " + m.error : "routing...";
    var s = "to " + m.session;
    if (m.answers.length) return s;
    return m.acked ? s + " - working" : s;
  }

  function bubble(view, item, mine) {
    var row = el("div", "row " + (mine ? "mine" : "theirs"));
    row.id = "m-" + item.id;
    var b = el("div", "bubble");
    if (item.re) b.appendChild(quoteBlock(view, item.re));
    var body = el("div", "body");
    if (mine) body.textContent = item.text;
    else renderText(body, item.text);
    b.appendChild(body);
    var meta = el("div", "meta");
    if (mine && item.state !== undefined) {
      var st = el("span", "st " + item.state + (item.error ? " err" : ""), ownerStatus(item));
      meta.appendChild(st);
      if (item.state === "pending" && item.error) {
        var cancel = el("button", "cancel", "Cancel");
        cancel.type = "button";
        cancel.addEventListener("click", function (event) {
          event.stopPropagation();
          post("cancel", {id: item.id}).then(sync);
        });
        meta.appendChild(cancel);
      }
    }
    meta.appendChild(el("span", "tm", time(item.at)));
    b.appendChild(meta);
    b.addEventListener("click", function (event) {
      if (event.target.closest("a, button")) return;
      startQuote(item.id, item.text);
    });
    row.appendChild(b);
    return row;
  }

  function render() {
    var view = fold();
    var atBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 80;
    var frag = document.createDocumentFragment();
    var accepted = {};
    view.order.forEach(function (id) {
      var m = view.byId[id];
      if (m.cid) accepted[m.cid] = true;
      frag.appendChild(bubble(view, m, true));
      m.answers.forEach(function (a) { frag.appendChild(bubble(view, a, false)); });
    });
    // Messages still on their way to the box.
    outbox.forEach(function (o) {
      if (accepted[o.cid]) return;
      var row = bubble(view, {id: "local-" + o.cid, text: o.text, re: o.re, at: o.at}, true);
      row.querySelector(".meta").insertBefore(el("span", "st pending", "sending..."), row.querySelector(".tm"));
      frag.appendChild(row);
    });
    if (!view.order.length && !outbox.length) {
      var empty = el("div", "empty");
      empty.appendChild(el("p", null, "Send a message to this workspace. The box picks the session it belongs to, or starts a new one, and the answer appears here quoting your message."));
      empty.appendChild(el("p", null, "Tap any message to reply to it: the reply goes to the same session."));
      frag.appendChild(empty);
    }
    list.replaceChildren(frag);
    if (atBottom || render.first !== false) list.scrollTop = list.scrollHeight;
    render.first = false;
    notifyNew(view);
  }

  // ------------------------------------------------------------ quoting

  function startQuote(id, text) {
    quoting = id;
    quoteText.textContent = clip(text, 160);
    quoteBar.hidden = false;
    input.focus();
  }

  document.getElementById("quote-clear").addEventListener("click", function () {
    quoting = null;
    quoteBar.hidden = true;
  });

  // ------------------------------------------------------------ network

  function setStatus(ok) {
    statusDot.className = ok ? "on" : "off";
    statusDot.title = ok ? "Connected" : "Offline - messages wait here until the box is reachable";
  }

  function post(action, body) {
    return fetch(api + action, {
      method: "POST",
      credentials: "same-origin",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body),
    }).then(function (r) {
      if (r.status === 401 || r.status === 403) throw new Error("auth");
      if (!r.ok) throw new Error("http " + r.status);
      return r.json();
    });
  }

  var flushing = false;
  function flush() {
    if (flushing || !outbox.length) return;
    flushing = true;
    var item = outbox[0];
    post("send", {text: item.text, re: item.re, cid: item.cid}).then(function () {
      outbox.shift();
      saveOutbox();
      setStatus(true);
      flushing = false;
      sync();
      flush();
    }, function (error) {
      flushing = false;
      setStatus(false);
      if (error.message === "auth") return authLost();
      setTimeout(flush, 5000);
    });
  }

  function sync() {
    if (fetching) { refetch = true; return fetching; }
    var url = api + "history?after=" + next + "&epoch=" + encodeURIComponent(epoch);
    fetching = fetch(url, {credentials: "same-origin", cache: "no-store"}).then(function (r) {
      if (r.status === 401 || r.status === 403) throw new Error("auth");
      if (!r.ok) throw new Error("http " + r.status);
      return r.json();
    }).then(function (data) {
      if (data.full) records = [];
      epoch = data.epoch;
      next = data.next;
      records = records.concat(data.records);
      setStatus(true);
      render();
    }, function (error) {
      setStatus(false);
      if (error.message === "auth") authLost();
    }).then(function () {
      fetching = null;
      if (refetch) { refetch = false; sync(); }
    });
    return fetching;
  }

  function authLost() {
    // The box's login cookie expired (it lasts 30 days). A full navigation
    // gets the browser's sign-in prompt; a fetch never shows one.
    document.getElementById("signin").hidden = false;
  }

  var stream = null;
  function listen() {
    if (!window.EventSource || stream) return;
    stream = new EventSource(api + "events");
    stream.addEventListener("chat", function () { sync(); });
    stream.onopen = function () { setStatus(true); };
    stream.onerror = function () {
      setStatus(false);
      // The daemon caps open streams; when it is busy, fall back to polling.
      if (stream.readyState === EventSource.CLOSED) { stream = null; setTimeout(listen, 10000); }
    };
  }

  setInterval(function () { if (!stream || stream.readyState !== 1) sync(); flush(); }, 15000);
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden) { sync(); flush(); }
  });
  window.addEventListener("online", function () { sync(); flush(); });

  // ------------------------------------------------------------ composing

  function grow() {
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 160) + "px";
  }
  input.addEventListener("input", grow);

  function send() {
    var text = input.value.trim();
    if (!text) return;
    outbox.push({cid: newCid(), text: text, re: quoting, at: Math.floor(Date.now() / 1000)});
    saveOutbox();
    input.value = "";
    grow();
    quoting = null;
    quoteBar.hidden = true;
    render();
    list.scrollTop = list.scrollHeight;
    flush();
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    send();
    input.focus();
  });
  input.addEventListener("keydown", function (event) {
    // Enter sends on a keyboard; Shift+Enter is a new line. On a phone the
    // return key stays a new line, and the send button sends.
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing && matchMedia("(pointer: fine)").matches) {
      event.preventDefault();
      send();
    }
  });

  // ------------------------------------------------------------ notifications

  var registration = null;
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register(root.getAttribute("data-sw"), {scope: "./"}).then(function (reg) {
      registration = reg;
    }, function () { /* the app still works without it */ });
  }

  function updateNotifyButton() {
    var can = "Notification" in window;
    notifyButton.hidden = !can || Notification.permission !== "default";
  }
  notifyButton.addEventListener("click", function () {
    Notification.requestPermission().then(updateNotifyButton);
  });
  updateNotifyButton();

  function notifyNew(view) {
    var ids = Object.keys(view.answers);
    if (seenAnswers === null) {
      seenAnswers = {};
      ids.forEach(function (id) { seenAnswers[id] = true; });
      return;
    }
    ids.forEach(function (id) {
      if (seenAnswers[id]) return;
      seenAnswers[id] = true;
      if (!document.hidden || !("Notification" in window) || Notification.permission !== "granted") return;
      var answer = view.answers[id];
      var title = root.getAttribute("data-title");
      var options = {body: clip(answer.text, 200), tag: id, data: {url: location.href}};
      if (registration && registration.showNotification) registration.showNotification(title, options);
      else new Notification(title, options);
    });
  }

  // ------------------------------------------------------------ start

  render.first = true;
  sync().then(function () { flush(); listen(); });
})();
