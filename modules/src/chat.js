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
// (the server deduplicates on the client id). Every change to the outbox runs
// inside a Web Lock, re-reads the stored outbox first and touches only its own
// entry, and other tabs pick the change up from the storage event, so two open
// tabs never drop each other's queued messages. If the browser refuses the
// write (storage full), the in-memory outbox becomes the source of truth and
// the queued messages are marked as not surviving a reload.
(function () {
  "use strict";
  var root = document.getElementById("chat");
  var api = root.getAttribute("data-api");
  var list = document.getElementById("messages");
  var workspace = document.getElementById("workspace");
  var form = document.getElementById("composer");
  var input = document.getElementById("text");
  // With the software keyboard up the home indicator is covered, so the
  // composer must not keep its bottom safe-area padding (it shows as a large
  // empty margin). A hardware keyboard also focuses the field but does not
  // shrink the viewport, so detect the keyboard by the lost height.
  var baseHeight = window.innerHeight;
  var baseWidth = window.innerWidth;
  function syncKeyboard() {
    var focused = document.activeElement === input;
    // A width change is a rotation or window resize, not a keyboard: start over.
    if (window.innerWidth !== baseWidth) {
      baseWidth = window.innerWidth;
      baseHeight = window.innerHeight;
    }
    if (!focused) baseHeight = window.innerHeight;
    form.classList.toggle("kbd", focused && window.innerHeight < baseHeight - 120);
  }
  input.addEventListener("focus", syncKeyboard);
  input.addEventListener("blur", function () { baseHeight = window.innerHeight; syncKeyboard(); });
  window.addEventListener("resize", syncKeyboard);
  var quoteBar = document.getElementById("quote");
  var quoteText = document.getElementById("quote-text");
  var statusDot = document.getElementById("status");
  var notifyButton = document.getElementById("notify");
  // Keyed by the absolute API URL: every workspace on this origin has its own
  // outbox, so a queue typed in one can never be sent to another.
  var storeKey = "agent-box-chat:" + new URL(api, location.href).href;
  var TEXT_MAX = 16000;   // the server's CHAT_TEXT_MAX
  var FILE_MAX = 10 * 1024 * 1024;   // the server's CHAT_MEDIA_MAX
  var FILE_COUNT = 5;                // the server's CHAT_MEDIA_COUNT
  var RASTER = {"image/png": 1, "image/jpeg": 1, "image/gif": 1, "image/webp": 1};
  var chips = document.getElementById("chips");
  var attachButton = document.getElementById("attach");
  var micButton = document.getElementById("mic");
  var AUDIO = {"audio/webm": 1, "audio/ogg": 1, "audio/mp4": 1, "audio/mpeg": 1, "audio/wav": 1};
  var recording = null;     // the live recording: {recorder, stream, chunks, timer, started, cancelled}
  var fileInput = document.getElementById("file");
  var staged = [];          // files picked for the next message: {file, error, url}
  var sending = false;      // uploading the staged files

  var epoch = "";
  var next = 0;
  var records = [];
  var quoting = null;
  var quoteVersion = 0;     // bumped when the owner picks or clears a quote, not when an id is remapped
  var outbox = loadOutbox();
  var unsaved = false;      // the last outbox write was refused: memory is the only copy
  var localOnly = {};       // cids only this tab holds (added while writes fail)
  var removedHere = {};     // cids this tab discarded while writes fail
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

  // True when the write went through. localStorage can accept a small probe
  // and still refuse the whole outbox, so the real write is the only test.
  function saveOutbox() {
    try {
      localStorage.setItem(storeKey + ":outbox", JSON.stringify(outbox));
      return true;
    } catch (e) {
      return false;   // private mode or full: the outbox lives in memory only
    }
  }

  // Read-modify-write, atomic across tabs: it runs under a Web Lock (every tab
  // of this workspace asks for the same one), starting from what is stored now
  // rather than this tab's snapshot. While a write is failing, this tab's own
  // list is the superset, so it is the base instead. Returns a promise; the
  // change itself runs in one synchronous step.
  function changeOutbox(change) {
    function run() {
      var items = unsaved ? outbox : loadOutbox();
      var before = {};
      items.forEach(function (o) { before[o.cid] = true; });
      outbox = change(items) || items;
      var after = {};
      outbox.forEach(function (o) { after[o.cid] = true; });
      unsaved = !saveOutbox();
      if (!unsaved) {
        localOnly = {};
        removedHere = {};
        return;
      }
      // Track what this tab changed that storage does not have, so a later
      // storage event from another tab can be merged without resurrecting a
      // draft that tab discarded, and without losing one only this tab holds.
      var stored = {};
      loadOutbox().forEach(function (o) { stored[o.cid] = true; });
      outbox.forEach(function (o) { if (!stored[o.cid]) localOnly[o.cid] = true; });
      Object.keys(before).forEach(function (cid) {
        if (!after[cid]) { removedHere[cid] = true; delete localOnly[cid]; }
      });
    }
    // Counted so an automatic reload (see checkVersion) never lands between
    // a send clearing the composer and its outbox write running.
    writesPending += 1;
    function done() { writesPending -= 1; }
    var result = (navigator.locks && navigator.locks.request)
      ? navigator.locks.request(storeKey + ":outbox-lock", run)
      : Promise.resolve().then(run);
    result.then(done, done);
    return result;
  }
  var writesPending = 0;

  window.addEventListener("storage", function (event) {
    if (event.key !== storeKey + ":outbox") return;
    var stored = loadOutbox();
    if (unsaved) {
      // What storage holds now (so a draft another tab discarded stays gone),
      // minus what this tab discarded, plus what only this tab has.
      var inStorage = {};
      stored.forEach(function (o) { inStorage[o.cid] = true; });
      var mine = outbox.filter(function (o) { return localOnly[o.cid] && !inStorage[o.cid]; });
      outbox = stored.filter(function (o) { return !removedHere[o.cid]; }).concat(mine);
    } else {
      outbox = stored;
    }
    render();
    flush();
  });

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

  // A small, safe Markdown subset for answers. Blocks: fenced code, headings
  // (# to ###), bullet and numbered lists, block quotes and paragraphs. Inline:
  // code, bold, italics, [text](http-link), bare links and line breaks.
  // Everything is built as DOM nodes from text, never as HTML, so an answer
  // cannot inject markup. Anything else (tables, images, nesting) shows as the
  // plain text it is.
  function renderText(container, text) {
    var parts = String(text).split(/```/);
    parts.forEach(function (part, i) {
      if (i % 2 === 1) {
        var pre = el("pre");
        pre.appendChild(el("code", null, part.replace(/^[A-Za-z0-9_+-]*\n/, "").replace(/\n$/, "")));
        container.appendChild(pre);
      } else {
        renderBlocks(container, part);
      }
    });
  }

  var BLOCK = {
    heading: /^(#{1,3})[ \t]+(.+?)[ \t#]*$/,
    bullet: /^[ \t]{0,3}[-*+][ \t]+(.*)$/,
    number: /^[ \t]{0,3}\d{1,9}[.)][ \t]+(.*)$/,
    quote: /^[ \t]{0,3}>[ \t]?(.*)$/,
  };

  function renderBlocks(container, text) {
    var lines = text.replace(/^\n+|\n+$/g, "").split("\n");
    var i = 0;
    while (i < lines.length) {
      var line = lines[i];
      var m;
      if (line.trim() === "") {
        i++;
      } else if ((m = BLOCK.heading.exec(line))) {
        renderInline(container.appendChild(el("div", "h h" + m[1].length)), m[2]);
        i++;
      } else if (BLOCK.bullet.test(line) || BLOCK.number.test(line)) {
        var kind = BLOCK.bullet.test(line) ? "bullet" : "number";
        var list = el(kind === "bullet" ? "ul" : "ol");
        while (i < lines.length && (m = BLOCK[kind].exec(lines[i]))) {
          renderInline(list.appendChild(el("li")), m[1]);
          i++;
        }
        container.appendChild(list);
      } else if (BLOCK.quote.test(line)) {
        var quote = el("blockquote");
        var inner = [];
        while (i < lines.length && (m = BLOCK.quote.exec(lines[i]))) {
          inner.push(m[1]);
          i++;
        }
        renderInline(quote, inner.join("\n"));
        container.appendChild(quote);
      } else {
        var para = [];
        while (i < lines.length && lines[i].trim() !== "" && !BLOCK.heading.test(lines[i]) &&
               !BLOCK.bullet.test(lines[i]) && !BLOCK.number.test(lines[i]) && !BLOCK.quote.test(lines[i])) {
          para.push(lines[i]);
          i++;
        }
        renderInline(container.appendChild(el("p")), para.join("\n"));
      }
    }
  }

  function link(container, href, label) {
    var a = el("a", null, label);
    a.href = href;
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    container.appendChild(a);
  }

  // Your own messages stay literal text (no Markdown), but bare URLs are links.
  function linkify(container, text) {
    text = String(text);
    var pattern = /https?:\/\/(?:[^\s<>()"]|\([^\s<>()"]{0,500}\)){0,2000}(?:[^\s<>()"'.,;:!?]|\([^\s<>()"]{0,500}\))/gi;
    var last = 0;
    var match;
    while ((match = pattern.exec(text))) {
      if (match.index > last) container.appendChild(document.createTextNode(text.slice(last, match.index)));
      link(container, match[0], match[0]);
      last = pattern.lastIndex;
    }
    if (last < text.length) container.appendChild(document.createTextNode(text.slice(last)));
  }

  function renderInline(container, text) {
    var pattern = new RegExp([
      "(`[^`\\n]+`)",                                  // 1 code
      "(\\*\\*[^*\\n]+\\*\\*)",                        // 2 bold
      "(\\[[^\\]\\n]+\\]\\(https?:\\/\\/[^\\s()<>]+\\))", // 3 [text](url)
      "(https?:\\/\\/[^\\s<>()]+[^\\s<>().,;:!?'\"])",   // 4 bare link
      "((?:^|[\\s(])\\*[^*\\s][^*\\n]*?\\*(?![\\w*]))",  // 5 *italic*
      "((?:^|[\\s(])_[^_\\s][^_\\n]*?_(?![\\w]))",     // 6 _italic_
      "(\\n)",                                        // 7 line break
    ].join("|"), "g");
    var last = 0;
    var match;
    while ((match = pattern.exec(text))) {
      if (match.index > last) container.appendChild(document.createTextNode(text.slice(last, match.index)));
      if (match[1]) {
        container.appendChild(el("code", null, match[1].slice(1, -1)));
      } else if (match[2]) {
        container.appendChild(el("strong", null, match[2].slice(2, -2)));
      } else if (match[3]) {
        var split = match[3].lastIndexOf("](");
        link(container, match[3].slice(split + 2, -1), match[3].slice(1, split));
      } else if (match[4]) {
        link(container, match[4], match[4]);
      } else if (match[5]) {
        var star = match[5].indexOf("*");
        if (star > 0) container.appendChild(document.createTextNode(match[5].slice(0, star)));
        container.appendChild(el("em", null, match[5].slice(star + 1, -1)));
      } else if (match[6]) {
        var lead = match[6].indexOf("_");
        if (lead > 0) container.appendChild(document.createTextNode(match[6].slice(0, lead)));
        container.appendChild(el("em", null, match[6].slice(lead + 1, -1)));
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
        byId[r.id] = {id: r.id, text: r.text || "", files: r.files || [], re: r.re, at: r.at, cid: r.cid, claimed: false,
                      state: "pending", session: null, error: null, acked: false, answers: []};
        order.push(r.id);
      } else if (r.t === "out") {
        var parent = byId[r.re];
        if (parent) {
          var answer = {id: r.id, text: r.text || "", files: r.files || [], at: r.at, re: r.re};
          parent.answers.push(answer);
          answers[r.id] = answer;
        }
      } else if (byId[r.id]) {
        var m = byId[r.id];
        if (r.t === "claim" && m.state === "pending") m.claimed = true;
        else if (r.t === "wait" && m.state === "pending") { m.error = r.error; m.claimed = false; }
        else if (r.t === "routed") { m.state = "routed"; m.session = r.session; m.error = null; m.claimed = false; }
        else if (r.t === "cancel" && m.state === "pending" && !m.claimed) m.state = "cancelled";
        else if (r.t === "ack") m.acked = true;
        else if (r.t === "transcript") m.transcript = r.text || "";
      }
    });
    return {byId: byId, order: order, answers: answers};
  }

  function lookup(view, id) {
    return view.byId[id] || view.answers[id] || null;
  }

  function ofItem(item) {
    // What stands for a message in a quote or a notification: its text, or
    // the names of its files when it has none.
    if (item.text) return item.text;
    if (item.transcript) return item.transcript;
    return (item.files || []).map(function (f) { return f.name; }).join(", ");
  }

  function sizeText(n) {
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return Math.round(n / 1024) + " KB";
    return (n / (1024 * 1024)).toFixed(1) + " MB";
  }

  // Attachments of a message. The box decides what shows inline: only a
  // common raster image (its own check of the file's bytes) is an <img>;
  // everything else is a download chip. The names are text, never markup.
  function filesBlock(files) {
    var box = el("div", "files");
    files.forEach(function (f) {
      if (!f || typeof f.id !== "string") return;
      var url = api + "media/" + encodeURIComponent(f.id);
      if (AUDIO[f.type]) {
        box.appendChild(audioPlayer(f, url));
      } else if (RASTER[f.type]) {
        var a = el("a", "thumb");
        a.href = url;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        var img = el("img");
        img.src = url;
        img.alt = f.name || "image";
        img.loading = "lazy";
        a.appendChild(img);
        box.appendChild(a);
      } else {
        var d = el("a", "file");
        d.href = url + "?download=1";
        d.setAttribute("download", f.name || "file");
        d.appendChild(el("span", "nm", f.name || "file"));
        d.appendChild(el("span", "sz", sizeText(f.size || 0)));
        box.appendChild(d);
      }
    });
    return box;
  }

  // A voice message plays from a blob: the page fetches the bytes with its own
  // sign-in and gives the player a blob URL, so the box serves audio as a plain
  // download like every other file and no range requests are needed.
  var audioCache = {};   // attachment url -> {audio, objectUrl}: one blob per clip, however often the rows are rebuilt
  function audioPlayer(f, url) {
    var row = el("div", "voice");
    var play = el("button", "play", "\u25b6 " + (f.name || "voice message"));
    play.type = "button";
    var audio = null;
    function bind(a) {
      audio = a;
      a.addEventListener("play", function () { play.textContent = "\u275a\u275a " + (f.name || "voice message"); });
      a.addEventListener("pause", function () { play.textContent = "\u25b6 " + (f.name || "voice message"); });
      a.addEventListener("ended", function () { play.textContent = "\u25b6 " + (f.name || "voice message"); });
      if (!a.paused) play.textContent = "\u275a\u275a " + (f.name || "voice message");
    }
    if (audioCache[url]) bind(audioCache[url]);
    play.addEventListener("click", function (event) {
      event.stopPropagation();
      if (audio) { if (audio.paused) audio.play(); else audio.pause(); return; }
      play.disabled = true;
      fetch(url, {credentials: "same-origin"}).then(function (r) {
        if (!r.ok) throw new Error("http " + r.status);
        return r.arrayBuffer();
      }).then(function (bytes) {
        audioCache[url] = new Audio(URL.createObjectURL(new Blob([bytes], {type: f.type})));
        bind(audioCache[url]);
        play.disabled = false;
        return audio.play();
      }).catch(function () {
        play.disabled = false;
        play.textContent = "Could not play";
      });
    });
    row.appendChild(play);
    return row;
  }

  function clip(text, n) {
    // Quotes and notifications show plain text: drop the Markdown markers.
    text = String(text).replace(/```[A-Za-z0-9_+-]*/g, " ").replace(/\[([^\]\n]+)\]\(https?:\/\/[^\s()]+\)/g, "$1").replace(/^[ \t]*(#{1,3}[ \t]+|>[ \t]?)/gm, "").replace(/\*\*|`/g, "").replace(/\s+/g, " ").trim();
    return text.length > n ? text.slice(0, n - 3) + "..." : text;
  }

  function quoteBlock(view, id) {
    var target = lookup(view, id);
    var block = el("button", "q");
    block.type = "button";
    block.appendChild(el("span", "qwho", target && view.answers[id] ? "Box" : "You"));
    block.appendChild(el("span", "qtext", target ? clip(ofItem(target), 140) : "(an older message)"));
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
    if (m.state === "pending") return m.error && !m.claimed ? "waiting to route: " + m.error : "routing...";
    var s = "to " + m.session;
    if (m.answers.length) return s;
    return m.acked ? s + " - working" : s;
  }

  // tap-to-reply begin
  // A tap on a bubble shows only its session's messages (a second tap shows
  // all again); the reply button on the bubble quotes it. The decision waits a moment: a double-click
  // (its second click cancels the first) selects a word, and a tap inside
  // selected text clears the selection only after the click event, so the
  // selection is read when the timer fires, not at click time. Text that is
  // still selected then is a selection, not a tap.
  var TAP_DELAY = 250;
  function tapToReply(item) {
    var timer = null;
    return function (event) {
      if (event.target.closest("a, button")) return;
      // Focus now, inside the tap: iOS opens the keyboard only for a focus()
      // made during the gesture, not from the timer below.
      input.focus({preventScroll: true});
      if (timer !== null) { clearTimeout(timer); timer = null; return; }
      timer = setTimeout(function () {
        timer = null;
        var sel = window.getSelection && window.getSelection();
        if (sel && !sel.isCollapsed && sel.toString().length > 0) return;
        toggleThread(item);
      }, TAP_DELAY);
    };
  }
  // tap-to-reply end

  var sentFrom = {};       // cid -> thread it was sent from, until the router names the session
  var threadOnly = null;   // session whose messages alone are shown
  var threadChip = document.getElementById("thread");
  threadChip.addEventListener("click", function () { threadOnly = null; render(); });

  // In a single-thread view a message with no quote of its own goes to the
  // viewed session: it quotes the newest message there, which is what routes it.
  function threadTarget() {
    if (!threadOnly) return null;
    var view = fold();
    var last = null;
    view.order.forEach(function (id) {
      if (view.byId[id].session === threadOnly) last = view.byId[id];
    });
    if (!last) return null;
    return last.answers.length ? last.answers[last.answers.length - 1].id : last.id;
  }

  function toggleThread(item) {
    if (!item.session) return;   // not routed yet: no thread to show
    threadOnly = threadOnly === item.session ? null : item.session;
    render();
  }

  // Octicons (MIT) copy-16, check-16 and reply-16; static strings, never user data.
  var SVG_OPEN = '<svg width="16" height="16" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="';
  var ICON_COPY = SVG_OPEN +
    "M0 6.75C0 5.784.784 5 1.75 5h1.5a.75.75 0 0 1 0 1.5h-1.5a.25.25 0 0 0-.25.25v7.5c0 .138.112.25.25.25h7.5a.25.25 0 0 0 .25-.25v-1.5a.75.75 0 0 1 1.5 0v1.5A1.75 1.75 0 0 1 9.25 16h-7.5A1.75 1.75 0 0 1 0 14.25Z" +
    "M5 1.75C5 .784 5.784 0 6.75 0h7.5C15.216 0 16 .784 16 1.75v7.5A1.75 1.75 0 0 1 14.25 11h-7.5A1.75 1.75 0 0 1 5 9.25Zm1.75-.25a.25.25 0 0 0-.25.25v7.5c0 .138.112.25.25.25h7.5a.25.25 0 0 0 .25-.25v-7.5a.25.25 0 0 0-.25-.25Z" +
    '"/></svg>';
  var ICON_CHECK = SVG_OPEN +
    'M13.78 4.22a.75.75 0 0 1 0 1.06l-7.25 7.25a.75.75 0 0 1-1.06 0L2.22 9.28a.751.751 0 0 1 .018-1.042.751.751 0 0 1 1.042-.018L6 10.94l6.72-6.72a.75.75 0 0 1 1.06 0Z' +
    '"/></svg>';

  var ICON_REPLY = SVG_OPEN +
    "M6.78 1.97a.75.75 0 0 1 0 1.06L3.81 6h6.44A4.75 4.75 0 0 1 15 10.75v2.5a.75.75 0 0 1-1.5 0v-2.5a3.25 3.25 0 0 0-3.25-3.25H3.81l2.97 2.97a.749.749 0 0 1-.326 1.275.749.749 0 0 1-.734-.215L1.47 7.28a.75.75 0 0 1 0-1.06l4.25-4.25a.75.75 0 0 1 1.06 0Z" +
    '"/></svg>';

  function copyText(text, button) {
    function done(ok) {
      if (ok) button.innerHTML = ICON_CHECK; else button.textContent = "!";
      button.title = ok ? "Copied" : "Copy failed";
      setTimeout(function () {
        button.innerHTML = ICON_COPY;
        button.title = "Copy the text of this message";
      }, 1200);
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () { done(true); }, function () { done(false); });
      return;
    }
    var ta = el("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    var ok = false;
    try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
    ta.remove();
    done(ok);
  }

  function bubble(view, item, mine) {
    var row = el("div", "row " + (mine ? "mine" : "theirs"));
    row.id = "m-" + item.id;
    var b = el("div", "bubble");
    if (item.re) b.appendChild(quoteBlock(view, item.re));
    var body = el("div", "body");
    if (mine) linkify(body, item.text);
    else renderText(body, item.text);
    if (body.childNodes.length || !(item.files || []).length) b.appendChild(body);
    if ((item.files || []).length) b.appendChild(filesBlock(item.files));
    var meta = el("div", "meta");
    if (mine && item.state !== undefined) {
      var routed = item.state === "routed" && item.session;
      var st = el("span", "st " + item.state + (item.error ? " err" : ""), routed ? "to " : ownerStatus(item));
      if (routed) {
        // The session name links to its tab in the terminal workspace.
        var link = el("a", "open", item.session);
        link.href = workspace.getAttribute("href") + "?tab=" + encodeURIComponent(item.session);
        link.target = "_blank";
        link.rel = "noopener";
        link.addEventListener("click", function (event) { event.stopPropagation(); });
        st.appendChild(link);
        if (item.acked && !item.answers.length) st.appendChild(document.createTextNode(" - working"));
      }
      meta.appendChild(st);
      if (item.state === "pending" && item.error && !item.claimed) {
        var cancel = el("button", "cancel", "Cancel");
        cancel.type = "button";
        cancel.addEventListener("click", function (event) {
          event.stopPropagation();
          post("cancel", {id: item.id}).then(sync, function (error) {
            // 409: it was routed meanwhile; the refreshed history shows where.
            if (error.message === "auth") authLost();
            sync();
          });
        });
        meta.appendChild(cancel);
      }
    }
    if (mine && item.transcript !== undefined && (item.files || []).some(function (f) { return AUDIO[f.type]; })) {
      b.insertBefore(el("div", "transcript", item.transcript || "(no speech recognised)"), b.querySelector(".meta") || null);
    }
    meta.appendChild(el("span", "tm", time(item.at)));
    b.appendChild(meta);
    b.addEventListener("click", tapToReply(item));
    if (item.session) {
      b.tabIndex = 0;
      b.addEventListener("keydown", function (event) {
        if (event.target === b && event.key === "Enter") toggleThread(item);
      });
    }
    var reply = el("button", "replybtn");
    reply.innerHTML = ICON_REPLY;
    reply.type = "button";
    reply.title = "Reply to this message";
    reply.setAttribute("aria-label", "Reply to this message");
    reply.addEventListener("click", function (event) {
      event.stopPropagation();
      startQuote(item.id, ofItem(item));
    });
    var tools = el("div", "rowtools");
    var copy = el("button", "replybtn copybtn");
    copy.innerHTML = ICON_COPY;
    copy.type = "button";
    copy.title = "Copy the text of this message";
    copy.setAttribute("aria-label", "Copy the text of this message");
    copy.addEventListener("click", function (event) {
      event.stopPropagation();
      copyText(ofItem(item), copy);
    });
    tools.appendChild(copy);
    tools.appendChild(reply);
    row.appendChild(b);
    row.appendChild(tools);
    return row;
  }

  function render() {
    var view = fold();
    var atBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 80;
    var frag = document.createDocumentFragment();
    var accepted = {};
    threadChip.hidden = !threadOnly;
    root.classList.toggle("threaded", !!threadOnly);
    if (threadOnly) {
      threadChip.textContent = threadOnly + " \u00d7";
      threadChip.title = "Showing only " + threadOnly + ". Tap to show all.";
      threadChip.setAttribute("aria-label", "Showing only " + threadOnly + ". Show all.");
    }
    view.order.forEach(function (id) {
      var m = view.byId[id];
      if (m.cid) accepted[m.cid] = true;
      if (threadOnly && m.session !== threadOnly && !(m.state === "pending" && sentFrom[m.cid] === threadOnly)) return;
      frag.appendChild(bubble(view, m, true));
      m.answers.forEach(function (a) { a.session = m.session; frag.appendChild(bubble(view, a, false)); });
    });
    // Messages still on their way to the box.
    outbox.forEach(function (o) {
      // Refusals and broken quotes stay visible; so does a message sent from this thread.
      if (accepted[o.cid] || (threadOnly && o.thread !== threadOnly && !o.failed && !(quoteProblem(o) || {}).broken)) return;
      var row = bubble(view, {id: "local-" + o.cid, text: o.text, files: o.files, re: o.thread ? null : o.re, at: o.at}, true);
      var meta = row.querySelector(".meta");
      var tm = row.querySelector(".tm");
      if (o.failed) {
        // Refused for good (too long, bad text): it no longer blocks the
        // queue, and the owner decides what to do with it.
        meta.insertBefore(el("span", "st pending err", "not sent: " + o.failed), tm);
        meta.insertBefore(outboxButton("Edit", function () {
          var back = o.files || [];
          if (staged.length + back.length > FILE_COUNT) {
            note("Cannot edit: the message has " + back.length + " files and the composer already holds " +
                 staged.length + " (at most " + FILE_COUNT + "). Send or remove some first.");
            return;
          }
          input.value = o.text;
          // Files the box already holds go back as chips that need no upload.
          var gone = /no longer on the box/.test(o.failed || "");
          back.forEach(function (f) {
            staged.push({file: {name: f.name, size: f.size, type: f.type}, url: null,
                         error: gone ? "expired: remove it and attach it again" : null, uploaded: gone ? null : f});
          });
          renderChips();
          grow();
          dropLocal(o.cid);
          input.focus();
        }), tm);
        meta.insertBefore(outboxButton("Discard", function () { dropLocal(o.cid); }), tm);
      } else {
        var problem = quoteProblem(o);
        if (problem && problem.broken) {
          meta.insertBefore(el("span", "st pending err", "not sent: " + problem.broken), tm);
          meta.insertBefore(outboxButton("Send without quote", function () {
            changeOutbox(function (items) {
              items.forEach(function (x) { if (x.cid === o.cid) x.re = null; });
            }).then(outboxChanged, outboxChanged);
          }), tm);
          meta.insertBefore(outboxButton("Discard", function () { dropLocal(o.cid); }), tm);
        } else {
          meta.insertBefore(el("span", "st pending" + (unsaved ? " err" : ""),
            unsaved ? "sending... (not saved: it will be lost if you close the app)" : "sending..."), tm);
        }
      }
      frag.appendChild(row);
    });
    if (!view.order.length && !outbox.length) {
      var empty = el("div", "empty");
      empty.appendChild(el("p", null, "Send a message to this workspace. The box picks the session it belongs to, or starts a new one, and the answer appears here quoting your message."));
      empty.appendChild(el("p", null, "Tap a message to show only its session; use the reply arrow beside it to reply to it. The reply goes to the same session."));
      frag.appendChild(empty);
    }
    list.replaceChildren(frag);
    if (atBottom || render.first !== false) list.scrollTop = list.scrollHeight;
    render.first = false;
    notifyNew(view);
  }

  function outboxButton(label, action) {
    var button = el("button", "cancel", label);
    button.type = "button";
    button.addEventListener("click", function (event) {
      event.stopPropagation();
      action();
    });
    return button;
  }

  function dropLocal(cid) {
    changeOutbox(function (items) {
      return items.filter(function (o) { return o.cid !== cid; });
    }).then(outboxChanged, outboxChanged);
  }

  // After an outbox change, whether or not the lock request succeeded: show
  // what this tab holds and try to send.
  function outboxChanged() {
    render();
    flush();
  }

  // ------------------------------------------------------------ quoting

  function startQuote(id, text) {
    quoting = id;
    quoteVersion++;
    quoteText.textContent = clip(text, 160);
    quoteBar.hidden = false;
    input.focus();
  }

  document.getElementById("quote-clear").addEventListener("click", function () {
    quoting = null;
    quoteVersion++;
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
      if (r.ok) return r.json();
      return r.json().catch(function () { return {}; }).then(function (body) {
        var error = new Error("http " + r.status);
        error.status = r.status;
        error.reason = body.reason || "refused (" + r.status + ")";
        throw error;
      });
    });
  }

  // A quote of a message that was itself still in the outbox carries its
  // local id until that message is accepted. The accepted id replaces it (the
  // acceptance below rewrites the queue, and history can map it too); until
  // then the dependent message waits, and if the quoted one can never arrive
  // the owner chooses: send without the quote, or discard. A local id is never
  // sent: the box refuses it, and dropping the quote silently would lose the
  // router's reply hint.
  function resolveQuote(re) {
    if (typeof re !== "string" || re.indexOf("local-") !== 0) return re;
    var cid = re.slice(6);
    for (var i = 0; i < records.length; i++) {
      if (records[i].t === "in" && records[i].cid === cid) return records[i].id;
    }
    return null;
  }

  // null: ready to send. {wait: true}: the quoted message is still on its way.
  // {broken: "..."}: it never will be, and the owner has to decide.
  function quoteProblem(item) {
    if (typeof item.re !== "string" || item.re.indexOf("local-") !== 0) return null;
    if (resolveQuote(item.re)) return null;
    var cid = item.re.slice(6);
    var earlier = outbox.filter(function (o) { return o.cid === cid; })[0];
    if (earlier) {
      return earlier.failed || quoteProblem(earlier) ? {broken: "the message it quotes was not sent"} : {wait: true};
    }
    return {broken: "the message it quotes is no longer available"};
  }

  var flushing = false;
  function flush() {
    // The oldest message that can go now. One that is parked, or whose quote
    // cannot be resolved, does not hold back the messages that do not depend on it.
    var item = outbox.filter(function (o) { return !o.failed && !quoteProblem(o); })[0];
    if (flushing || !item) return;
    flushing = true;
    post("send", {text: item.text, files: item.files, re: resolveQuote(item.re), cid: item.cid}).then(function (answer) {
      var accepted = answer && answer.id ? answer.id : null;
      // The message being composed may quote this one too.
      if (quoting === "local-" + item.cid && accepted) quoting = accepted;
      return changeOutbox(function (items) {
        return items.filter(function (o) { return o.cid !== item.cid; }).map(function (o) {
          // Later messages quoting this one now quote its accepted id. With no
          // id (accepted long ago and compacted away) the local id stays and
          // the dependent message asks the owner what to do.
          if (o.re === "local-" + item.cid && accepted) o.re = accepted;
          return o;
        });
      }).then(function () {
        setStatus(true);
        flushing = false;
        sync();
        flush();
      });
    }, function (error) {
      flushing = false;
      if (error.message === "auth") { setStatus(false); return authLost(); }
      if (error.status === 400 || error.status === 413 || error.status === 415) {
        // Refused for good: park it, so the messages behind it still go.
        setStatus(true);
        return changeOutbox(function (items) {
          items.forEach(function (o) { if (o.cid === item.cid) o.failed = error.reason; });
        }).then(function () {
          render();
          flush();
        });
      }
      setStatus(!!error.status);
      setTimeout(flush, error.status === 429 ? 30000 : 5000);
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
      // Questions of answers that arrived in this update, which the first
      // load left out as too old: they go in front, and only the ones the
      // app does not hold already.
      var held = {};
      records.forEach(function (r) { if (r.t === "in") held[r.id] = true; });
      var older = (data.older || []).filter(function (r) {
        return !held[r.t === "out" ? r.re : r.id];
      });
      records = older.concat(records, data.records);
      setStatus(true);
      render();
    }, function (error) {
      setStatus(false);
      if (error.message === "auth") { authLost(); return; }
      // The poll skips history while the event stream is open, and the stream
      // only speaks when the log changes: without this, an answer announced
      // by an event whose fetch failed stays hidden until the next change.
      setTimeout(sync, 5000);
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

  // A phone keeps the installed app suspended for days, so its script can be
  // older than the box. Compare the rev this page was served with against the
  // box's current one: on a change, reload when nothing is being typed, else
  // show a bar. A build without a rev (a dev run) never checks.
  var servedRev = root.getAttribute("data-rev") || "";
  function checkVersion() {
    if (!servedRev) return;
    fetch(api + "version", {credentials: "same-origin", cache: "no-store"}).then(function (r) {
      return r.ok ? r.json() : null;
    }).then(function (data) {
      if (!data || !data.rev || data.rev === servedRev) return;
      // Reload by itself only when nothing would be lost: no draft, no staged
      // files, no message waiting in the outbox or still being written to it.
      if (!input.value && !staged.length && !outbox.length && !writesPending) { location.reload(); return; }
      document.getElementById("update").hidden = false;
    }).catch(function () { /* offline: the next check tries again */ });
  }
  // The bar's link would drop a typed draft or staged files: ask first.
  document.getElementById("update-reload").addEventListener("click", function (event) {
    if ((input.value || staged.length) && !confirm("Reload now? Your unsent message and attachments will be lost.")) {
      event.preventDefault();
    }
  });
  setInterval(function () { if (!document.hidden) checkVersion(); }, 600000);
  checkVersion();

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
    if (!document.hidden) { sync(); flush(); checkVersion(); }
  });
  window.addEventListener("online", function () { sync(); flush(); });

  // wake-lock begin
  // iOS dims and locks the screen while the owner dictates, because dictation
  // is not touch input, and that ends the dictation. Hold a screen wake lock
  // while the field has the focus. The browser drops it when the page is
  // hidden, so take it again when the page is visible and the field is still
  // focused. A browser without the API just keeps the old behavior.
  var wakeLock = null;
  var wakePending = false;
  function holdScreen() {
    if (!navigator.wakeLock || wakeLock || wakePending || document.hidden || document.activeElement !== input) return;
    wakePending = true;
    navigator.wakeLock.request("screen").then(function (lock) {
      wakePending = false;
      wakeLock = lock;
      lock.addEventListener("release", function () { if (wakeLock === lock) wakeLock = null; });
      if (document.hidden || document.activeElement !== input) releaseScreen();
    }, function () { wakePending = false; });
  }
  function releaseScreen() {
    var lock = wakeLock;
    wakeLock = null;
    if (lock) lock.release().catch(function () {});
  }
  input.addEventListener("focus", holdScreen);
  input.addEventListener("blur", releaseScreen);
  document.addEventListener("visibilitychange", holdScreen);
  // wake-lock end

  // ------------------------------------------------------------ floating bars

  // The header and composer float over the list (see chat.css); tell the list
  // how tall they are, and keep the view pinned to the end if it was there.
  var topBar = document.getElementById("top");
  var bottomBar = document.getElementById("bottom");
  function measureBars() {
    var atEnd = list.scrollHeight - list.scrollTop - list.clientHeight < 80;
    root.style.setProperty("--top-h", topBar.offsetHeight + "px");
    root.style.setProperty("--bottom-h", bottomBar.offsetHeight + "px");
    if (atEnd) list.scrollTop = list.scrollHeight;
  }
  if (window.ResizeObserver) {
    var barObserver = new ResizeObserver(measureBars);
    barObserver.observe(topBar);
    barObserver.observe(bottomBar);
  }
  measureBars();

  // ------------------------------------------------------------ composing

  function grow() {
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 160) + "px";
  }
  input.addEventListener("input", function () {
    input.setCustomValidity("");
    grow();
  });

  function send() {
    var text = input.value.trim();
    if (sending || (!text && !staged.length)) return;
    if (text.length > TEXT_MAX) {
      input.setCustomValidity("Too long: " + text.length + " characters, the limit is " + TEXT_MAX + ".");
      input.reportValidity();
      return;
    }
    if (staged.some(function (s) { return s.error; })) return;
    var quoteAtSend = quoteVersion;
    var item = {cid: newCid(), text: text, re: quoting, at: Math.floor(Date.now() / 1000)};
    if (!item.re && threadOnly) {
      item.re = threadTarget();
      if (item.re) { item.thread = threadOnly; sentFrom[item.cid] = threadOnly; }
    }
    function clearDraft() {
      // Text or a quote changed while the files were uploading is the next
      // draft: only what was submitted is cleared.
      if (input.value.trim() === text) {
        input.value = "";
        // iOS keeps a dictation session open across a programmatic clear and
        // types the rest of the phrase into the emptied field. Blurring ends it;
        // the submit handler focuses the field again.
        input.blur();
        grow();
      }
      if (quoteVersion === quoteAtSend) {
        quoting = null;
        quoteBar.hidden = true;
      }
    }
    function queue() {
      clearDraft();
      changeOutbox(function (items) { items.push(item); }).then(function () {
        list.scrollTop = list.scrollHeight;
        outboxChanged();
      }, outboxChanged);
    }
    if (!staged.length) { queue(); return; }
    // A message with files is never queued offline (the files live only in
    // this page until the box holds them): it is sent now, in order, and if
    // the box cannot be reached the draft and its chips stay, with the reason.
    if (outbox.some(function (o) { return !o.failed; })) {
      note("Earlier messages are still sending. Send this one when they are through.");
      return;
    }
    sending = true;
    renderChips();
    var batch = staged.slice();   // a file picked during the upload is the next draft
    batch.reduce(function (chain, s) {
      return chain.then(function () {
        if (s.uploaded) return null;
        return upload(s.file).then(function (file) { s.uploaded = file; });
      });
    }, Promise.resolve()).then(function () {
      item.files = batch.map(function (s) { return s.uploaded; });
      // The same attempt keeps its id, so a send whose answer was lost is not
      // sent twice; an edited draft is a new message.
      var key = JSON.stringify([text, item.re, item.files.map(function (f) { return f.id; })]);
      if (!attempt || attempt.key !== key) attempt = {key: key, cid: item.cid};
      return post("send", {text: text, files: item.files, re: resolveQuote(item.re), cid: attempt.cid});
    }).then(function () {
      attempt = null;
      batch.forEach(function (s) { if (s.url) URL.revokeObjectURL(s.url); });
      staged = staged.filter(function (s) { return batch.indexOf(s) < 0; });
      sending = false;
      chipNote = "";
      clearDraft();
      renderChips();
      sync();
    }, function (error) {
      sending = false;
      if (error && error.message === "auth") { authLost(); }
      if (error && /no longer on the box/.test(error.reason || "")) {
        // The box swept an upload before the send: a chip with its file goes up
        // again next time; one restored from the box has nothing to send.
        batch.forEach(function (s) {
          if (s.file instanceof Blob) delete s.uploaded;
          else { s.error = "expired: remove it and attach it again"; delete s.uploaded; }
        });
      }
      note("Not sent: " + ((error && error.reason) || "is the box reachable? Your message and files are still here. Send again."));
      renderChips();
    });
  }
  var attempt = null;

  function upload(file) {
    return fetch(api + "upload", {
      method: "POST",
      credentials: "same-origin",
      headers: {"Content-Type": "application/octet-stream", "X-Chat-Name": encodeURIComponent(file.name || "file")},
      body: file,
    }).then(function (r) {
      if (r.status === 401 || r.status === 403) throw new Error("auth");
      return r.json().catch(function () { return {}; }).then(function (body) {
        if (r.ok && body.file) return body.file;
        var error = new Error("http " + r.status);
        error.reason = body.reason || "upload refused (" + r.status + ")";
        throw error;
      });
    });
  }

  function note(text) {
    chipNote = text;
    renderChips();
  }
  var chipNote = "";

  function stage(files) {
    chipNote = "";
    Array.prototype.forEach.call(files, function (file) {
      // A live or starting recording holds the last slot for its clip.
      if (staged.length >= FILE_COUNT - (recording || starting ? 1 : 0)) { chipNote = "At most " + FILE_COUNT + " files per message."; return; }
      var entry = {file: file, error: null, url: null};
      if (file.size > FILE_MAX) entry.error = "larger than " + (FILE_MAX / (1024 * 1024)) + " MB";
      else if (!file.size) entry.error = "empty";
      if (RASTER[file.type] && !entry.error) entry.url = URL.createObjectURL(file);
      staged.push(entry);
    });
    renderChips();
  }

  function renderChips() {
    chips.replaceChildren();
    staged.forEach(function (s, i) {
      var chip = el("div", "chip" + (s.error ? " bad" : ""));
      if (s.url) {
        var img = el("img");
        img.src = s.url;
        img.alt = "";
        chip.appendChild(img);
      }
      chip.appendChild(el("span", "nm", s.file.name || "file"));
      chip.appendChild(el("span", s.error ? "why" : "sz", s.error || sizeText(s.file.size)));
      var remove = el("button");
      remove.type = "button";
      remove.title = "Remove";
      remove.setAttribute("aria-label", "Remove " + (s.file.name || "file"));
      remove.disabled = sending;
      remove.textContent = "\u00d7";
      remove.addEventListener("click", function () {
        if (s.url) URL.revokeObjectURL(s.url);
        staged.splice(staged.indexOf(s), 1);
        renderChips();
      });
      chip.appendChild(remove);
      chips.appendChild(chip);
    });
    if (chipNote) chips.appendChild(el("div", "chip bad", chipNote));
    chips.hidden = !staged.length && !chipNote;
  }

  // ---------------------------------------------------------- voice messages

  var RECORD_MAX = 5 * 60 * 1000;   // five minutes: the box transcribes at most 15, and a note stays short
  function recorderType() {
    var wanted = ["audio/webm;codecs=opus", "audio/webm", "audio/mp4", "audio/ogg;codecs=opus"];
    for (var i = 0; i < wanted.length; i++) {
      if (window.MediaRecorder && MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(wanted[i])) return wanted[i];
    }
    return "";
  }

  function micState(text) {
    micButton.classList.toggle("on", !!recording);
    micButton.title = recording ? "Stop and attach the recording" : "Record a voice message";
    micButton.setAttribute("aria-label", micButton.title);
    if (text !== undefined) note(text);
  }

  function stopRecording(cancel) {
    if (!recording) return;
    recording.cancelled = !!cancel;
    clearInterval(recording.timer);
    if (recording.recorder.state !== "inactive") recording.recorder.stop();
  }

  var starting = false;   // getUserMedia is pending: a second tap must not start a second recorder
  function startRecording() {
    chipNote = "";
    if (starting) return;
    if (staged.length >= FILE_COUNT) { note("At most " + FILE_COUNT + " files per message. Remove one first."); return; }
    starting = true;
    navigator.mediaDevices.getUserMedia({audio: true}).then(function (stream) {
      var recorder, type = recorderType();
      try {
        recorder = type ? new MediaRecorder(stream, {mimeType: type}) : new MediaRecorder(stream);
        recorder.start();
      } catch (e) {
        stream.getTracks().forEach(function (t) { t.stop(); });
        throw e;
      }
      starting = false;
      var state = {recorder: recorder, stream: stream, chunks: [], started: Date.now(), cancelled: false, timer: 0};
      recording = state;
      recorder.addEventListener("dataavailable", function (event) { if (event.data && event.data.size) state.chunks.push(event.data); });
      recorder.addEventListener("stop", function () {
        clearInterval(state.timer);
        state.stream.getTracks().forEach(function (t) { t.stop(); });
        recording = null;
        var blob = new Blob(state.chunks, {type: recorder.mimeType || type || "audio/webm"});
        if (state.cancelled || !blob.size) { micState(""); return; }
        var ext = /mp4/.test(blob.type) ? "m4a" : /ogg/.test(blob.type) ? "ogg" : "webm";
        var stamp = new Date().toISOString().slice(0, 16).replace(/[-:T]/g, "");
        micState("");
        stage([new File([blob], "voice-" + stamp + "." + ext, {type: blob.type})]);
      });
      state.timer = setInterval(function () {
        var seconds = Math.floor((Date.now() - state.started) / 1000);
        note("Recording " + Math.floor(seconds / 60) + ":" + ("0" + (seconds % 60)).slice(-2) + " - tap the mic to stop");
        if (Date.now() - state.started >= RECORD_MAX) stopRecording(false);
      }, 500);
      micState("Recording 0:00 - tap the mic to stop");
    }).catch(function (error) {
      starting = false;
      recording = null;
      micState(error && error.name === "NotAllowedError"
        ? "The microphone is blocked. Allow it for this site in the browser settings."
        : "Could not start the microphone.");
    });
  }

  if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder) {
    micButton.addEventListener("click", function () {
      if (recording) stopRecording(false);
      else if (!sending) startRecording();
    });
  } else {
    micButton.hidden = true;
  }

  attachButton.addEventListener("click", function () { fileInput.click(); });
  fileInput.addEventListener("change", function () {
    stage(fileInput.files);
    fileInput.value = "";
  });
  // Paste of an image (or file) from the clipboard. Pasted text still pastes.
  input.addEventListener("paste", function (event) {
    var files = event.clipboardData && event.clipboardData.files;
    if (files && files.length) {
      event.preventDefault();
      stage(files);
    }
  });
  // Drag and drop anywhere on the page.
  function hasFiles(event) {
    return event.dataTransfer && Array.prototype.indexOf.call(event.dataTransfer.types || [], "Files") >= 0;
  }
  document.addEventListener("dragover", function (event) {
    if (!hasFiles(event)) return;
    event.preventDefault();
    document.body.id = "dropzone";
  });
  document.addEventListener("dragleave", function (event) {
    if (event.target === document.documentElement || !event.relatedTarget) document.body.removeAttribute("id");
  });
  document.addEventListener("drop", function (event) {
    document.body.removeAttribute("id");
    if (!hasFiles(event)) return;
    event.preventDefault();
    stage(event.dataTransfer.files);
  });

  // send-focus begin
  // send() blurs the field to end an iOS dictation session. Focusing it again
  // in the same tick undoes that and the dictation keeps recording. So the
  // field keeps the focus only when the send did not come from a finger: Enter
  // in the field, Enter/Space on the send button (a click with detail 0), or a
  // mouse or pen click. A touch tap leaves it off. The input method decides,
  // not pointer precision: a phone can have a hardware keyboard.
  function keepsFocus(event) {
    return event.detail === 0 || (!!event.pointerType && event.pointerType !== "touch");
  }
  var keepFocus = false;
  function refocus(keep) {
    if (keep) input.focus();
  }
  form.addEventListener("click", function (event) { keepFocus = keepsFocus(event); }, true);
  // send-focus end

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    send();
    refocus(keepFocus);
  });
  input.addEventListener("keydown", function (event) {
    // Enter sends on a keyboard; Shift+Enter is a new line. On a phone the
    // return key stays a new line, and the send button sends.
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing && matchMedia("(pointer: fine)").matches) {
      event.preventDefault();
      send();
      refocus(true);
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
    Notification.requestPermission().then(updateNotifyButton, updateNotifyButton);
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
      var options = {body: clip(ofItem(answer) || "Sent a file", 200), tag: id, data: {url: location.href}};
      if (registration && registration.showNotification) registration.showNotification(title, options);
      else new Notification(title, options);
    });
  }

  // ------------------------------------------------------------ start

  render.first = true;
  sync().then(function () { flush(); listen(); });
})();
