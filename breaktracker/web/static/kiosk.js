// Break room scan page: works in full-screen kiosk Chromium AND in a normal browser tab.
// A keyboard-wedge scanner types the code + Enter into the hidden input, which must keep focus.
(function () {
  "use strict";
  var RESULT_MS = parseInt(document.body.dataset.resultMs, 10) || 4000;
  var input = document.getElementById("scan");
  var idle = document.getElementById("idle"), result = document.getElementById("result");
  var scanbox = document.getElementById("scanbox"), flash = document.getElementById("flash");
  var REFRESH_MS = parseInt(document.body.dataset.refreshMs, 10) || 5000;
  var $ = function (id) { return document.getElementById(id); };
  var manualOpen = false, timer = null, audio = null;

  // ---- sounds (WebAudio, generated; no files) ----
  function ctx() {
    if (!audio) { try { audio = new (window.AudioContext || window.webkitAudioContext)(); } catch (e) { return null; } }
    if (audio.state === "suspended") audio.resume();
    return audio;
  }
  function tone(freqs, dur, type) {
    var a = ctx(); if (!a) return;
    var t = a.currentTime;
    freqs.forEach(function (f, i) {
      var o = a.createOscillator(), g = a.createGain();
      o.type = type || "sine"; o.frequency.value = f;
      g.gain.setValueAtTime(0.0001, t + i * dur);
      g.gain.exponentialRampToValueAtTime(0.35, t + i * dur + 0.01);
      g.gain.exponentialRampToValueAtTime(0.0001, t + (i + 1) * dur - 0.01);
      o.connect(g); g.connect(a.destination); o.start(t + i * dur); o.stop(t + (i + 1) * dur);
    });
  }
  var SOUND = {
    out: function () { tone([988, 740], 0.16); },          // down: leaving
    "in": function () { tone([660, 880, 1175], 0.12); },   // up: back to work
    err: function () { tone([220, 180], 0.25, "square"); },
    dup: function () { tone([520], 0.10); }
  };

  // ---- clock ----
  // Always the SERVER's clock and Example Site time, never the screen PC's own clock or timezone (11-25:
  // a break-room PC with a wrong clock showed the wrong time). offset = server - this PC, from /api/scan/onbreak.
  var offset = 0, TZ = "America/New_York";
  function tick() {
    var d = new Date(Date.now() + offset);
    $("clock").textContent = d.toLocaleTimeString("en-US", { timeZone: TZ, hour: "numeric", minute: "2-digit" });
    $("date").textContent = d.toLocaleDateString("en-US", { timeZone: TZ, weekday: "long", month: "long", day: "numeric" });
  }
  tick(); setInterval(tick, 1000);

  // ---- live "in the break room" panel ----
  var people = [], warnMin = 8, limitMin = 10, liveOk = true;
  var R = { break_s: 600, breaks_per_shift: 2, break_warn_s: 480 };
  var ul = $("people"), countEl = $("count"), emptyEl = $("empty"), statusEl = $("live-status");
  function hm(iso) { return new Date(iso).toLocaleTimeString("en-US", { timeZone: TZ, hour: "numeric", minute: "2-digit" }); }
  var SIZES = ["l", "m", "s", "xs"], stacked = window.matchMedia("(orientation: portrait), (max-width: 820px)");
  var lastKey = "";
  function build(list, shown, more, cols, size) {
    ul.className = "people cols-" + cols + " size-" + size;
    ul.textContent = "";
    list.slice(0, shown).forEach(function (p) {
      var li = document.createElement("li");
      li.dataset.start = p.start;
      li.dataset.no = p.break_no || 1;
      li.dataset.firstOver = p.first_over ? "1" : "";
      var n = document.createElement("span"); n.className = "p-name"; n.textContent = p.name; n.title = p.name;
      var since = document.createElement("span"); since.className = "p-since";
      var t = document.createElement("span"); t.className = "p-timer";
      var left = document.createElement("span"); left.className = "p-left";
      li.appendChild(n); li.appendChild(t); li.appendChild(left); li.appendChild(since); ul.appendChild(li);   // left before since: CSS :empty + rule
    });
    if (more) { var m = document.createElement("li"); m.className = "person more"; m.textContent = "+" + more + " more"; ul.appendChild(m); }
    tickTimers();
  }
  function overflowing() { return ul.scrollHeight > ul.clientHeight + 1 || ul.scrollWidth > ul.clientWidth + 1; }
  // Rebuild only when the list or the screen size changes; then shrink until everything fits.
  function drawPeople() {
    var key = JSON.stringify(people) + "|" + window.innerWidth + "x" + window.innerHeight;
    if (key === lastKey) return tickTimers();
    lastKey = key;
    countEl.textContent = people.length;
    emptyEl.classList.toggle("hidden", people.length > 0);
    ul.classList.toggle("hidden", people.length === 0);
    var L = BTView.layout(people.length), shown = L.shown, more = L.more, cols = L.cols;
    var i = SIZES.indexOf(L.size);
    build(people, shown, more, cols, SIZES[i]);
    if (stacked.matches) return;                       // phones/portrait: the page scrolls instead
    while (overflowing()) {
      if (i < SIZES.length - 1) i++;                   // smaller cards first
      else if (cols === 1) cols = 2;                   // then two columns
      else if (shown > 1) { shown--; more = people.length - shown; }   // then "+N more"
      else break;
      build(people, shown, more, cols, SIZES[i]);
    }
  }
  function tickTimers() {
    var now = Date.now() + offset;
    Array.prototype.forEach.call(ul.querySelectorAll("li[data-start]"), function (li) {
      var ms = now - Date.parse(li.dataset.start), a = BTView.breakState(ms, parseInt(li.dataset.no, 10), R);
      li.className = "person " + a.level;
      li.querySelector(".p-timer").textContent = BTView.fmtElapsed(ms);
      li.querySelector(".p-since").textContent = (li.dataset.firstOver ? "\u26a0\u00a01st\u00a0break\u00a0over \u00b7 " : "") +
        a.label + " \u00b7 " + ("out since " + hm(li.dataset.start)).replace(/\s/g, "\u00a0");
      li.querySelector(".p-left").textContent = a.overText;
    });
  }
  window.addEventListener("resize", function () { lastKey = ""; drawPeople(); });
  function syncLive() {
    fetch("/api/scan/onbreak", { headers: { "X-BT": "1" }, cache: "no-store" })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (j) {
        offset = Date.parse(j.now) - Date.now();        // trust the server clock, not the screen's
        tick();
        warnMin = j.warn_min; limitMin = j.limit_min; if (j.rules) R = j.rules;
        // a deploy changed the page (B16+) or the confirm switch: reload when nobody is in the middle of something
        if ((j.build && j.build !== BUILD) || (j.scan_confirm != null && j.scan_confirm !== CONFIRM0)) {
          if (!win && !manualOpen && !qBusy && cw.classList.contains("hidden")) { location.reload(); return; }
        }
        people = BTView.sortLongest(j.people); liveOk = true; statusEl.textContent = ""; drawPeople();
      })
      .catch(function () { if (liveOk) { liveOk = false; statusEl.textContent = "Live list offline, retrying\u2026"; } });
  }
  syncLive(); setInterval(syncLive, REFRESH_MS); setInterval(drawPeople, 1000);
  // clicks on the panels never take focus away from the scanner input
  $("split").addEventListener("mousedown", function (e) { e.preventDefault(); });

  // ---- focus forever (and say so when the browser takes it away) ----
  var focusbar = $("focusbar");
  function focusScan() {
    if (!manualOpen && document.activeElement !== input) input.focus({ preventScroll: true });
    // A normal tab loses keyboard focus when the user clicks the address bar, another window, etc.
    // The scanner's keystrokes then go elsewhere: show a big "click here" bar until focus is back.
    var ok = manualOpen || (document.hasFocus() && document.activeElement === input);
    focusbar.classList.toggle("hidden", ok);
  }
  setInterval(focusScan, 400);
  input.addEventListener("blur", function () { setTimeout(focusScan, 0); });
  input.addEventListener("focus", focusScan);
  window.addEventListener("focus", function () { setTimeout(focusScan, 0); });
  window.addEventListener("blur", focusScan);
  window.addEventListener("pageshow", focusScan);
  document.addEventListener("visibilitychange", focusScan);
  document.addEventListener("click", function (e) { if (!manualOpen && e.target.id !== "cantscan") focusScan(); });
  focusbar.addEventListener("click", function () { ctx(); input.focus({ preventScroll: true }); focusScan(); });

  function show(kind, state, name, detailNodes, note) {
    clearTimeout(timer);
    scanbox.className = "scanbox " + kind;
    flash.className = "flash"; void flash.offsetWidth; flash.className = "flash on " + kind;   // 1.2 s colour flash
    $("r-state").textContent = state;
    $("r-name").textContent = name || "";
    var det = $("r-detail"); det.textContent = "";
    (detailNodes || []).forEach(function (n) { det.appendChild(typeof n === "string" ? document.createTextNode(n) : n); });
    $("r-note").textContent = note || "";
    idle.classList.add("hidden"); result.classList.remove("hidden");
    (SOUND[kind] || SOUND.err)();
    timer = setTimeout(function () { result.classList.add("hidden"); idle.classList.remove("hidden"); scanbox.className = "scanbox idle"; }, RESULT_MS);
    if (kind === "out" || kind === "in") syncLive();
  }
  function span(text, cls) { var s = document.createElement("span"); s.className = cls; s.textContent = text; return s; }

  function render(r) {
    var lead = r.method === "manual" ? "Entered by a lead. " : "";
    if (r.result === "out") {
      var no = r.break_no || 1, mins = Math.round((r.break_s || 600) / 60);
      if (r.first_break_alert) {                       // IT 11-20: 1st break went over the alert threshold
        var fa = r.first_break_alert, br = document.createElement("br");
        show("out", "ON BREAK", r.name, [BTView.ordinal(no) + " break \u00b7 " + mins + " minutes", br,
             span("\u26a0 1st break was " + BTView.fmtClock(fa.duration_s) + ", over the allowed time by " + BTView.fmtClock(fa.over_s), "mins over warn-pill")],
             lead + "Out at " + r.time + ". Scan again when you come back.");
      } else if (r.extra_break) {
        show("out", "ON BREAK", r.name, [span(BTView.ordinal(no) + " break: not allowed, tell your lead", "mins over")],
             lead + "Out at " + r.time + ".");
      } else {
        show("out", "ON BREAK", r.name, [BTView.ordinal(no) + " break \u00b7 " + mins + " minutes"],
             lead + (r.prev_no_return ? "Your last break had no return scan." : "Out at " + r.time + ". Scan again when you come back."));
      }
    } else if (r.result === "in") {
      var this_s = r.this_s != null ? r.this_s : r.minutes * 60;
      var det = r.over_s > 0
        ? [span("This break " + BTView.fmtClock(this_s) + ", " + (r.extra_break ? "extra break (not allowed)" : "over by " + BTView.fmtClock(r.over_s)), "mins over")]
        : [span("This break " + BTView.fmtClock(this_s), "mins")];
      show("in", "BACK TO WORK", r.name, det, lead + "Back at " + r.time + ".");
    } else if (r.result === "blocked") {
      show("err", "NO BREAKS LEFT", r.name, [r.name + " already took " + r.breaks_taken + " breaks today"],
           (r.no_return ? r.no_return + (r.no_return === 1 ? " break had" : " breaks had") + " no return scan. " : "") +
           "Nothing was recorded. Talk to your lead.");
    } else if (r.result === "debounced") {
      show("dup", "Already scanned", r.name, ["Your scan was recorded " + r.seconds + " s ago"], "");
    } else if (r.result === "inactive") {
      show("err", "BADGE DEACTIVATED", r.name, ["This badge no longer works"], "Ask your supervisor for a new badge.");
    } else if (r.result === "conflict") {
      show("err", "NOT RECORDED", r.name, ["The status changed meanwhile"], "Try again.");
    } else {
      show("err", "UNKNOWN BADGE", "", ["This code is not a break room badge"], "Ask your supervisor.");
    }
  }

  function post(url, body, extra) {
    var h = { "Content-Type": "application/json", "X-BT": "1", "X-BT-Version": "2" };
    for (var k in (extra || {})) h[k] = extra[k];
    return fetch(url, { method: "POST", headers: h, body: JSON.stringify(body), cache: "no-store" });
  }
  function offline() { show("err", "SYSTEM OFFLINE", "", ["Your scan was NOT recorded"], "Tell a supervisor."); }

  var busy = false;
  function instantScan(code) {                // web.scan_confirm = false: the scan records at once (pre-B16)
    busy = true;
    return post("/api/scan", { code: code })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(render).catch(offline).then(function () { busy = false; });
  }
  input.addEventListener("keydown", function (e) {
    ctx();                                   // keydown counts as a user gesture: unlocks audio
    if (e.key !== "Enter") return;            // (Enter only adds the scan: it never confirms the window)
    e.preventDefault();
    var code = input.value.trim(); input.value = "";
    if (!code) return;
    if (CONFIRM) { queue.push(code); pump(); return; }
    if (busy) return;
    instantScan(code);
  });

  // ---- B16: scan confirmation window (no PIN). A scan adds a row; "Yes, send" records everyone at THEIR scan time ----
  var CONFIRM = document.body.dataset.scanConfirm === "1", CONFIRM0 = CONFIRM, BUILD = document.body.dataset.build || "";
  var win = null, winDeadline = 0, queue = [], qBusy = false, closeTimer = null, sending = false, newRow = null;
  var cw = $("confirm");
  cw.addEventListener("mousedown", function (e) { e.preventDefault(); });      // the scanner input keeps the focus
  function cwView(which) {
    ["cw-open", "cw-closed", "cw-summary"].forEach(function (id) { $(id).classList.toggle("hidden", id !== which); });
    cw.classList.toggle("hidden", !which);
  }
  function cwMsg(t, cls) { var m = $("cw-msg"); m.textContent = t || ""; m.className = "cw-msg" + (cls ? " " + cls : ""); }
  function pump() {
    if (qBusy || !queue.length) return;
    qBusy = true;
    var code = queue.shift();
    post("/api/scan/window/add", { code: code, window: win ? win.token : null })
      .then(function (r) {
        if (r.status === 409) { CONFIRM = false; cwView(null); return instantScan(code); }   // switched off meanwhile
        if (!r.ok) throw new Error(r.status);
        return r.json().then(onAdd);
      })
      .catch(function () { if (win) { cwMsg("SYSTEM OFFLINE: that scan was not added. Scan again.", "bad"); SOUND.err(); } else offline(); })
      .then(function () { qBusy = false; pump(); });
  }
  function onAdd(j) {
    var hadWin = !!win;
    if (j.window) setWin(j.window); else if (j.previous) win = null;
    if (j.result === "added") {
      newRow = j.row; drawWin(); newRow = null; SOUND.dup();
      cwMsg(j.previous === "expired" && hadWin ? "The earlier list ran out of time: nothing was recorded for it." : "");
      return;
    }
    if (win) {                                        // an open window: say it inside the window
      drawWin();
      if (j.result === "duplicate") { cwMsg(j.name + " is already in the list", ""); SOUND.dup(); }
      else if (j.result === "full") { cwMsg("Max " + j.max + " people per list: press the green button first.", "bad"); SOUND.err(); }
      else if (j.result === "blocked") { cwMsg("NO BREAKS LEFT: " + j.name + " already took " + j.breaks_taken + " breaks today. Not added.", "bad"); SOUND.err(); }
      else if (j.result === "inactive") { cwMsg("Badge deactivated: " + j.name + ". Not added.", "bad"); SOUND.err(); }
      else { cwMsg("Unknown badge. Not added.", "bad"); SOUND.err(); }
      return;
    }
    render(j);                                        // no window: the normal big result (blocked / unknown / ...)
  }
  function setWin(state) { win = state; winDeadline = Date.now() + state.expires_in_s * 1000; }
  function actionNodes(r) {
    var d = document.createElement("div"); d.className = "cw-act";
    var b = document.createElement("b"), extra = [];
    if (r.action === "out") {
      b.textContent = "\u2192 BREAK \u00b7 " + BTView.ordinal(r.break_no || 1) + " break";
      if (r.extra_break) extra.push(span("not allowed", "pill over"));
      if (r.first_break_alert) extra.push(span("\u26a0 1st break was " + BTView.fmtClock(r.first_break_alert.duration_s), "pill warn"));
    } else {
      b.textContent = "\u2190 BACK TO WORK \u00b7 " + BTView.fmtClock(r.away_s || 0) + " away";
      if (r.extra_break) extra.push(span("extra break, not allowed", "pill over"));
      else if (r.over_s > 0) extra.push(span("over by " + BTView.fmtClock(r.over_s), "pill over"));
    }
    d.appendChild(b); extra.forEach(function (x) { d.appendChild(x); });
    d.appendChild(span("scanned " + r.time, "at"));
    return d;
  }
  function drawWin() {
    clearTimeout(closeTimer);
    if (!win || !win.rows.length) { win = null; cwView(null); return; }
    var nOut = win.out, nIn = win["in"], n = win.rows.length;
    var mixed = nOut && nIn;
    $("cw-title").textContent = mixed ? "Confirm: " + nOut + " to break, " + nIn + " back"
      : (nOut ? "Send to break (" + n + ")" : "Back to work (" + n + ")");
    $("cw-yes").textContent = mixed ? "Confirm: " + nOut + " to break, " + nIn + " back" : "Yes, send (" + n + ")";
    $("cw-yes").disabled = $("cw-cancel").disabled = sending;
    var ul = $("cw-rows"); ul.textContent = ""; ul.classList.toggle("cw-many", n > 3); ul.classList.toggle("cw-lots", n > 7);
    win.rows.forEach(function (r) {
      var li = document.createElement("li"); li.className = "cw-row " + r.action + (r.row === newRow ? " new" : "");
      var nm = document.createElement("span"); nm.className = "cw-name"; nm.textContent = r.name;
      var x = document.createElement("button"); x.type = "button"; x.className = "cw-x"; x.textContent = "\u2715";
      x.setAttribute("aria-label", "remove " + r.name);
      x.addEventListener("click", function () { removeRow(r.row); });
      li.appendChild(nm); li.appendChild(actionNodes(r)); li.appendChild(x); ul.appendChild(li);
      if (r.row === newRow) li.scrollIntoView({ block: "nearest" });
    });
    cwView("cw-open"); countdownWin();
  }
  function countdownWin() {
    if (!win) return;
    var left = winDeadline - Date.now();
    $("cw-countdown").textContent = "closes in " + BTView.fmtClock(Math.max(0, left) / 1000);
    $("cw-countdown").classList.toggle("low", left < 20000);
    if (left <= 0 && !sending && !qBusy) refreshWin();
  }
  setInterval(countdownWin, 250);
  var refreshing = false;
  function refreshWin() {                            // the server decides (its clock): expired, or still open
    if (refreshing || !win) return;
    refreshing = true;
    var tok = win.token;
    fetch("/api/scan/window?window=" + encodeURIComponent(tok), { headers: { "X-BT": "1", "X-BT-Version": "3" }, cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        if (!win || win.token !== tok) return;
        if (j.result === "open") { setWin(j.window); drawWin(); } else closed(j.result === "cancelled" ? "cancelled" : "expired");
      })
      .catch(function () { winDeadline = Date.now() + 3000; })
      .then(function () { refreshing = false; });
  }
  function closed(kind) {                            // expired or cancelled: NOTHING was recorded
    var rows = win ? win.rows : [];
    win = null; sending = false;
    $("cw-closed-title").textContent = kind === "expired" ? "TIME RAN OUT" : "CANCELLED";
    $("cw-closed-text").textContent = "Nothing was recorded." + (kind === "expired" ? " Scan the badges again." : "");
    var ul = $("cw-closed-list"); ul.textContent = "";
    rows.forEach(function (r) { var li = document.createElement("li"); li.textContent = r.name; ul.appendChild(li); });
    cwView("cw-closed"); SOUND.dup();
    clearTimeout(closeTimer); closeTimer = setTimeout(function () { if (!win) cwView(null); }, RESULT_MS);
  }
  function removeRow(row) {
    if (!win || sending) return;
    post("/api/scan/window/remove", { window: win.token, row: row }).then(function (r) { return r.json(); }).then(function (j) {
      if (j.window) { setWin(j.window); drawWin(); cwMsg(""); }
      else if (j.result === "emptied") { win = null; cwView(null); show("dup", "Cancelled", "", ["Nobody left in the list"], "Nothing was recorded."); }
      else if (j.result === "expired" || j.result === "cancelled") closed(j.result);
    }).catch(function () { cwMsg("SYSTEM OFFLINE: try again.", "bad"); });
  }
  $("cw-cancel").addEventListener("click", function () {
    if (!win || sending) return;
    var tok = win.token;
    closed("cancelled");
    post("/api/scan/window/cancel", { window: tok }).catch(function () {});   // if this fails the window expires: same result
  });
  $("cw-yes").addEventListener("click", function () {
    if (!win || sending) return;
    sending = true; drawWin(); cwMsg("Sending\u2026");
    var tok = win.token;
    post("/api/scan/window/confirm", { window: tok }).then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (j) {
        sending = false;
        if (j.result === "confirmed") summary(j);
        else if (j.result === "expired" || j.result === "cancelled") closed(j.result);
        else { win = null; cwView(null); show("err", "NOT RECORDED", "", ["The list was closed meanwhile"], "Scan again."); }
      })
      .catch(function () {                         // safe to press again: confirm is idempotent
        sending = false; if (win) { drawWin(); cwMsg("SYSTEM OFFLINE: nothing sent yet. Press the button again.", "bad"); SOUND.err(); }
      });
  });
  function sumLine(r) {
    var text, cls = "ok";
    if (r.result === "out") {
      text = "\u2713 ON BREAK \u00b7 " + BTView.ordinal(r.break_no || 1) + " break \u00b7 out at " + r.time;
      if (r.extra_break) { text += ", not allowed"; cls = "bad"; }
      else if (r.first_break_alert) { text += " \u00b7 \u26a0 1st break was " + BTView.fmtClock(r.first_break_alert.duration_s); cls = "warn"; }
    } else if (r.result === "in") {
      text = "\u2713 BACK TO WORK \u00b7 " + BTView.fmtClock(r.this_s || 0) + " \u00b7 back at " + r.time;
      if (r.over_s > 0) { text += r.extra_break ? ", extra break (not allowed)" : ", over by " + BTView.fmtClock(r.over_s); cls = "bad"; }
    } else { text = "NOT RECORDED: " + (r.reason || r.result); cls = r.blocked ? "bad" : "skip"; }
    return { text: text, cls: cls };
  }
  function summary(j) {
    win = null;
    $("cw-sum-title").textContent = "Recorded: " + j.recorded + (j.skipped ? " \u00b7 not recorded: " + j.skipped : "");
    var ul = $("cw-sum-list"); ul.textContent = "";
    j.results.forEach(function (r) {
      var l = sumLine(r), li = document.createElement("li"); li.className = l.cls;
      li.appendChild(span(r.name, "sum-name")); li.appendChild(span(l.text, "sum-text")); ul.appendChild(li);
    });
    cwView("cw-summary");
    var outs = j.results.some(function (r) { return r.result === "out"; });
    (j.skipped ? SOUND.err : (outs ? SOUND.out : SOUND["in"]))();
    flash.className = "flash"; void flash.offsetWidth; flash.className = "flash on " + (j.skipped ? "err" : outs ? "out" : "in");
    syncLive();
    clearTimeout(closeTimer); closeTimer = setTimeout(function () { if (!win) cwView(null); }, Math.max(RESULT_MS * 2, 8000));
  }
  $("cw-sum-ok").addEventListener("click", function () { if (!win) cwView(null); });

  // ---- "Can't scan?": ONE lead PIN -> a session (max 3 min, 60 s idle) of searches + batch out/in ----
  var sess = null, capAt = 0, idleAt = 0, idleMs = 60000, pin = "", selected = [], lastTouch = 0, cdTimer = null;
  var kbdTarget = null, MAXSEL = 20;
  function msg(t, cls) { var m = $("m-msg"); m.textContent = t || ""; m.className = "m-msg" + (cls ? " " + cls : ""); }
  function step(which) {
    ["m-pin", "m-session", "m-add", "m-dup", "m-summary"].forEach(function (id) { $(id).classList.toggle("hidden", id !== which); });
    $("kbd").classList.toggle("hidden", which !== "m-session" && which !== "m-add");
    kbdTarget = which === "m-session" ? $("mq") : which === "m-add" ? $("a-first") : null;
    if (kbdTarget) kbdTarget.focus({ preventScroll: true });
    var inSess = which !== "m-pin";
    $("m-done").classList.toggle("hidden", !inSess); $("m-countdown").classList.toggle("hidden", !inSess);
    $("m-cancel").classList.toggle("hidden", inSess);
  }
  Array.prototype.forEach.call(document.querySelectorAll(".kbd-target"), function (el) {
    el.addEventListener("focus", function () { kbdTarget = el; });
  });
  function dots() { var s = ""; for (var i = 0; i < 6; i++) s += i < pin.length ? "●" : "○"; $("pin-dots").textContent = s; }
  function hdr() { return { "X-BT": "1", "X-BT-Version": "2", "X-Kiosk-Session": sess }; }
  function sget(url) {
    return fetch(url, { headers: hdr(), cache: "no-store" }).then(function (r) { if (r.status === 401) throw new Error("expired"); return r.json(); });
  }
  function spost(url, body) {
    return post(url, body, { "X-Kiosk-Session": sess }).then(function (r) {
      if (r.status === 401) throw new Error("expired");
      return r.json().then(function (j) { j._status = r.status; return j; });
    });
  }
  function activity() {                       // any tap in the session keeps it alive (server idle = 60 s)
    if (!sess) return;
    idleAt = Date.now() + idleMs;
    if (Date.now() - lastTouch > 10000) { lastTouch = Date.now(); sget("/api/kiosk/session?touch=1").catch(expired); }
  }
  $("manual").addEventListener("pointerdown", activity);
  $("manual").addEventListener("keydown", activity);
  function countdown() {
    if (!sess) return;
    var left = Math.min(capAt, idleAt) - Date.now();
    $("m-countdown").textContent = BTView.fmtClock(left / 1000);
    $("m-countdown").classList.toggle("low", left < 15000);
    if (left <= 0) endSession("Session ended. Enter the PIN again to continue.");
  }
  function openManual() {
    manualOpen = true; sess = null; pin = ""; selected = []; dots(); msg(""); focusbar.classList.add("hidden");
    $("m-title").textContent = "Lead / supervisor PIN"; step("m-pin");
    $("manual").classList.remove("hidden"); input.blur();
    clearTimeout(cdTimer); cdTimer = setTimeout(function () { if (!sess) closeManual(); }, 60000);
  }
  function closeManual() {
    clearInterval(cdTimer); clearTimeout(cdTimer); manualOpen = false; sess = null; pin = ""; selected = [];
    $("manual").classList.add("hidden"); $("mq").value = ""; $("m-results").textContent = "";
    ["a-first", "a-last", "a-emp"].forEach(function (id) { $(id).value = ""; }); focusScan();
  }
  function expired() { endSession("Session ended. Enter the PIN again to continue."); }
  function endSession(why) {
    if (sess) post("/api/kiosk/session/end", {}, { "X-Kiosk-Session": sess }).catch(function () {});
    closeManual();
    if (why) show("dup", "Lead session ended", "", [why], "");
  }
  $("cantscan").addEventListener("click", openManual);
  $("m-cancel").addEventListener("click", closeManual);
  $("m-done").addEventListener("click", function () { endSession(null); });

  function pinKey(k) {
    msg("");
    if (k === "clear") pin = ""; else if (k === "back") pin = pin.slice(0, -1); else if (pin.length < 6) pin += k;
    dots();
    if (pin.length === 6) {
      var p = pin; pin = "";
      post("/api/kiosk/pin", { pin: p }).then(function (r) {
        return r.json().then(function (j) { return { s: r.status, j: j }; });
      }).then(function (x) {
        dots();
        if (x.s === 200 && x.j.session) {
          sess = x.j.session; capAt = Date.now() + x.j.session_seconds * 1000; idleMs = x.j.idle_seconds * 1000;
          idleAt = Date.now() + idleMs; lastTouch = Date.now();
          $("m-title").textContent = "Lead session · " + x.j.supervisor;
          clearTimeout(cdTimer); cdTimer = setInterval(countdown, 250); countdown();
          step("m-session"); drawSelected(); loadQuick();
        } else if (x.s === 423) { msg("Too many wrong PINs. Locked for " + Math.ceil(x.j.seconds / 60) + " min.", "bad"); SOUND.err(); setTimeout(closeManual, 4000); }
        else { msg("Wrong PIN", "bad"); SOUND.err(); }
      }).catch(function () { msg("System offline", "bad"); });
    }
  }
  var pad = $("pinpad");
  ["1", "2", "3", "4", "5", "6", "7", "8", "9", "clear", "0", "back"].forEach(function (k) {
    var b = document.createElement("button"); b.type = "button";
    b.textContent = k === "clear" ? "C" : k === "back" ? "⌫" : k;
    b.addEventListener("click", function () { pinKey(k); }); pad.appendChild(b);
  });
  document.addEventListener("keydown", function (e) {
    if (!manualOpen || $("m-pin").classList.contains("hidden")) return;
    if (/^[0-9]$/.test(e.key)) pinKey(e.key); else if (e.key === "Backspace") pinKey("back");
  });

  // on-screen keyboard (search box and the add form)
  var kbd = $("kbd");
  function typed() { if (kbdTarget === $("mq")) search(); }
  "1234567890QWERTYUIOPASDFGHJKL'ZXCVBNM-".split("").forEach(function (c) {
    var b = document.createElement("button"); b.type = "button"; b.textContent = c;
    b.addEventListener("mousedown", function (e) { e.preventDefault(); });
    b.addEventListener("click", function () {
      if (!kbdTarget) return;
      var v = kbdTarget.value, cap = kbdTarget !== $("mq") && kbdTarget !== $("a-emp") && (v === "" || / $|-$/.test(v));
      kbdTarget.value = v + (cap ? c : c.toLowerCase()); typed();
    });
    kbd.appendChild(b);
  });
  [["space", " "], ["⌫ delete", null], ["next field →", "next"]].forEach(function (x) {
    var b = document.createElement("button"); b.type = "button"; b.className = "wide"; b.textContent = x[0];
    b.addEventListener("mousedown", function (e) { e.preventDefault(); });
    b.addEventListener("click", function () {
      if (!kbdTarget) return;
      if (x[1] === "next") { var order = ["a-first", "a-last", "a-emp"], i = order.indexOf(kbdTarget.id);
        if (i >= 0) $(order[(i + 1) % 3]).focus(); return; }
      kbdTarget.value = x[1] === null ? kbdTarget.value.slice(0, -1) : kbdTarget.value + x[1]; typed();
    });
    kbd.appendChild(b);
  });

  // state text for a person: "working" / "on break · 1st break · 6:12"
  function stateText(p) {
    if (!p.on_break) return "working";
    return "on break · " + BTView.ordinal(p.break_no || 1) + " break" +
      (p.start ? " · " + BTView.fmtElapsed(Date.now() + offset - Date.parse(p.start)) : "");
  }
  function personButton(p, onPick) {
    var b = document.createElement("button"); b.type = "button";
    var picked = selected.some(function (s) { return s.id === p.id; });
    b.className = picked ? "picked" : "";
    b.textContent = p.name + (p.employee_id ? " · " + p.employee_id : "") + " ";
    var sm = document.createElement("small"); sm.textContent = picked ? "selected" : "(" + stateText(p) + ")"; b.appendChild(sm);
    b.addEventListener("click", function () { onPick(p); });
    return b;
  }
  function addSel(p) {
    if (selected.some(function (s) { return s.id === p.id; })) { msg(p.name + " is already selected."); return; }
    if (selected.length >= MAXSEL) { msg("Max " + MAXSEL + " people per action.", "bad"); return; }
    selected.push(p); msg("");
    $("mq").value = ""; $("m-results").textContent = ""; $("mq").focus({ preventScroll: true });
    drawSelected(); drawQuick();
  }
  function drawSelected() {
    var ul = $("m-selected"); ul.textContent = "";
    $("sel-count").textContent = selected.length;
    if (!selected.length) { var e = document.createElement("li"); e.className = "hint"; e.textContent = "Search or tap people on break to select them."; ul.appendChild(e); }
    selected.forEach(function (p) {
      var li = document.createElement("li"); li.className = p.on_break ? "sel on" : "sel";
      var n = document.createElement("span"); n.className = "sel-name"; n.textContent = p.name;
      var st = document.createElement("span"); st.className = "sel-state"; st.dataset.id = p.id; st.textContent = stateText(p);
      var x = document.createElement("button"); x.type = "button"; x.className = "sel-x"; x.textContent = "✕"; x.setAttribute("aria-label", "remove");
      x.addEventListener("click", function () { selected = selected.filter(function (s) { return s.id !== p.id; }); drawSelected(); drawQuick(); });
      li.appendChild(n); li.appendChild(st); li.appendChild(x); ul.appendChild(li);
    });
    var outN = selected.filter(function (p) { return !p.on_break; }).length, inN = selected.length - outN;
    $("b-out").textContent = "Send to break (" + outN + ")"; $("b-out").disabled = outN === 0;
    $("b-in").textContent = "Back to work (" + inN + ")"; $("b-in").disabled = inN === 0;
    $("b-out-note").textContent = outN && inN ? inN + " on break not included" : "";
    $("b-in-note").textContent = outN && inN ? outN + " working not included" : "";
  }
  setInterval(function () {                        // keep the "on break · 6:12" times ticking
    if (!sess) return;
    Array.prototype.forEach.call(document.querySelectorAll(".sel-state"), function (el) {
      var p = selected.filter(function (s) { return String(s.id) === el.dataset.id; })[0]; if (p) el.textContent = stateText(p);
    });
  }, 1000);
  var quick = [];
  function loadQuick() { sget("/api/kiosk/session/onbreak").then(function (rows) { quick = rows; drawQuick(); }).catch(expired); }
  function drawQuick() {
    var ul = $("m-quick"); ul.textContent = "";
    if (!quick.length) { var e = document.createElement("li"); e.className = "hint"; e.textContent = "Nobody on break."; ul.appendChild(e); }
    quick.forEach(function (p) { var li = document.createElement("li"); li.appendChild(personButton(p, addSel)); ul.appendChild(li); });
  }
  var sTimer = null;
  $("mq").addEventListener("input", function () { clearTimeout(sTimer); sTimer = setTimeout(search, 200); });
  function search() {
    var q = $("mq").value.trim(), ul = $("m-results");
    if (q.length < 2) { ul.textContent = ""; return; }
    sget("/api/kiosk/search?q=" + encodeURIComponent(q)).then(function (rows) {
      ul.textContent = "";
      if (!rows.length) {
        var li = document.createElement("li"); li.className = "hint";
        li.textContent = "No active associate found. New today? Use “+ Add new associate”."; ul.appendChild(li);
      }
      rows.forEach(function (p) { var li = document.createElement("li"); li.appendChild(personButton(p, addSel)); ul.appendChild(li); });
    }).catch(expired);
  }

  // ---- batch out / in ----
  function runBatch(action) {
    var ids = selected.filter(function (p) { return action === "out" ? !p.on_break : p.on_break; }).map(function (p) { return p.id; });
    if (!ids.length) return;
    $("b-out").disabled = $("b-in").disabled = true;
    spost("/api/kiosk/batch", { action: action, associate_ids: ids }).then(function (j) {
      if (j._status !== 200) { msg(j.error === "too_many" ? "Max " + j.max + " people per action." : "Not recorded.", "bad"); drawSelected(); return; }
      showSummary(action, j);
    }).catch(expired);
  }
  $("b-out").addEventListener("click", function () { runBatch("out"); });
  $("b-in").addEventListener("click", function () { runBatch("in"); });
  function line(r) {
    var name = r.name || ("#" + r.associate_id), text, cls = "ok";
    if (r.result === "out") {
      text = "✓ ON BREAK · " + BTView.ordinal(r.break_no || 1) + " break";
      if (r.extra_break) { text += ", not allowed (recorded)"; cls = "bad"; }
      if (r.first_break_alert) {
        text += " \u00b7 \u26a0 1st break was " + BTView.fmtClock(r.first_break_alert.duration_s) + ", over by " +
                BTView.fmtClock(r.first_break_alert.over_s);
        cls = "warn";
      }
    } else if (r.result === "in") {
      text = "✓ BACK TO WORK · " + BTView.fmtClock(r.this_s || 0);
      if (r.over_s > 0) { text += r.extra_break ? ", extra break (not allowed)" : ", over by " + BTView.fmtClock(r.over_s); cls = "bad"; }
    } else if (r.result === "skipped" || r.result === "debounced") { text = (r.blocked ? "NOT RECORDED: " : "skipped: ") + r.reason; cls = r.blocked ? "bad" : "skip"; }
    else if (r.result === "inactive") { text = "not recorded: badge deactivated"; cls = "bad"; }
    else { text = "not recorded (" + r.result + ")"; cls = "bad"; }
    return { name: name, text: text, cls: cls };
  }
  function showSummary(action, j) {
    var ul = $("sum-list"); ul.textContent = "";
    $("sum-title").textContent = (action === "out" ? "Sent to break: " : "Back to work: ") + j.recorded +
      (j.skipped ? " · not recorded: " + j.skipped : "");
    var undoIds = [];
    j.results.forEach(function (r) {
      var l = line(r), li = document.createElement("li"); li.className = l.cls;
      var n = document.createElement("span"); n.className = "sum-name"; n.textContent = l.name;
      var t = document.createElement("span"); t.className = "sum-text"; t.textContent = l.text;
      li.appendChild(n); li.appendChild(t);
      if (r.undo_id) {                      // B15: undo a mistaken entry until the session ends
        undoIds.push(r.undo_id);
        var u = document.createElement("button"); u.type = "button"; u.className = "undo"; u.textContent = "Undo";
        u.dataset.undo = r.undo_id;
        u.addEventListener("click", function () { doUndo([r.undo_id]); });
        li.appendChild(u);
      }
      li.dataset.undo = r.undo_id || "";
      ul.appendChild(li);
    });
    var all = $("sum-undo-all");
    all.classList.toggle("hidden", undoIds.length < 2);
    all.onclick = function () { doUndo(undoIds.slice().reverse()); };
    (j.results.some(function (r) { return line(r).cls === "bad"; }) ? SOUND.err : (action === "out" ? SOUND.out : SOUND["in"]))();
    var done = j.results.filter(function (r) { return r.result === "in" || r.result === "out"; }).map(function (r) { return r.associate_id; });
    selected = selected.filter(function (p) { return done.indexOf(p.id) < 0; });   // keep the skipped ones selected
    step("m-summary"); syncLive();
  }
  function doUndo(ids) {
    spost("/api/kiosk/undo", { undo_ids: ids }).then(function (j) {
      (j.results || []).forEach(function (r) {
        var li = document.querySelector('#sum-list li[data-undo="' + r.undo_id + '"]');
        if (!li) return;
        var t = li.querySelector(".sum-text"), b = li.querySelector(".undo");
        if (r.result === "undone") { t.textContent = "undone (nothing recorded)"; li.className = "skip"; if (b) b.remove(); }
        else { t.textContent += " \u00b7 can't undo: " + r.reason; }
      });
      if (j.undone) { SOUND.dup(); syncLive(); }
    }).catch(expired);
  }
  $("sum-ok").addEventListener("click", function () {
    step("m-session"); loadQuick();
    // refresh the state of whoever is still selected
    selected.forEach(function (p) {
      sget("/api/kiosk/search?q=" + encodeURIComponent(p.name)).then(function (rows) {
        var f = rows.filter(function (x) { return x.id === p.id; })[0];
        if (f) { p.on_break = f.on_break; p.break_no = f.break_no; p.start = f.start; drawSelected(); }
      }).catch(function () {});
    });
    drawSelected();
  });

  // ---- add a new associate (same session; daily cap per lead) ----
  $("m-addnew").addEventListener("click", function () {
    msg("");
    var parts = $("mq").value.trim().split(/\s+/).filter(Boolean);
    var cap = function (w) { return w ? w.charAt(0).toUpperCase() + w.slice(1) : ""; };
    $("a-first").value = cap(parts[0] || ""); $("a-last").value = cap(parts.slice(1).join(" ")); $("a-emp").value = "";
    step("m-add");
  });
  $("a-back").addEventListener("click", function () { msg(""); step("m-session"); });
  $("d-back").addEventListener("click", function () { msg(""); step("m-add"); });
  function create(force) {
    msg("");
    spost("/api/kiosk/associate", { first_name: $("a-first").value, last_name: $("a-last").value,
                                    employee_id: $("a-emp").value, force: !!force })
      .then(function (j) {
        if (j.result === "created") {
          step("m-session"); addSel(j.associate);
          msg("Added " + j.associate.name + ". Badge not printed yet: ask the admin. ", "good"); SOUND["in"]();
          if (j.undo_id) {
            var ub = document.createElement("button"); ub.type = "button"; ub.className = "undo"; ub.textContent = "Undo add";
            ub.addEventListener("click", function () {
              spost("/api/kiosk/undo", { undo_ids: [j.undo_id] }).then(function (u) {
                var r = (u.results || [])[0] || {};
                if (r.result === "undone") { selected = selected.filter(function (x) { return x.id !== j.associate.id; }); drawSelected(); msg("Removed " + j.associate.name + "."); }
                else msg("Can't undo: " + (r.reason || "error"), "bad");
              }).catch(expired);
            });
            $("m-msg").appendChild(ub);
          }
        } else if (j.result === "possible_duplicate") {
          var ul = $("d-list"); ul.textContent = "";
          j.matches.forEach(function (p) {
            var li = document.createElement("li");
            li.appendChild(personButton(p, function (q) { step("m-session"); addSel(q); })); ul.appendChild(li);
          });
          step("m-dup");
        } else if (j.result === "employee_id_taken") {
          msg(j.name ? "Employee ID already belongs to " + j.name + "." : "Employee ID belongs to a deactivated badge: ask the admin.", "bad"); SOUND.err();
        } else if (j.result === "cap_reached") {
          msg("Daily limit reached (" + j.max + " new associates). Ask the admin.", "bad"); SOUND.err();
        } else { msg(j.error || "Not created.", "bad"); SOUND.err(); }
      }).catch(expired);
  }
  $("a-create").addEventListener("click", function () { create(false); });
  $("d-force").addEventListener("click", function () { create(true); });
})();
