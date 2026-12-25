(function () {
  "use strict";
  var CSRF = document.querySelector('meta[name="csrf"]').content;
  var $ = function (id) { return document.getElementById(id); };
  // offset = server clock - this PC's clock (from the HTTP Date header), so timers use the SERVER's time
  var offset = 0;
  var srvNow = function () { return Date.now() + offset; };
  var tbody = $("onbreak"), data = [], LIMIT = parseFloat(tbody.dataset.limit) || 10;

  function draw() {
    tbody.textContent = "";
    if (!data.length) { var tr = document.createElement("tr"), td = document.createElement("td"); td.colSpan = 3; td.className = "muted"; td.textContent = "Nobody is on break."; tr.appendChild(td); tbody.appendChild(tr); return; }
    var now = srvNow();
    data.forEach(function (r) {
      var mins = (now - Date.parse(r.start)) / 60000, tr = document.createElement("tr");
      var a = document.createElement("td"); a.textContent = r.name;
      if (r.manual) { var t = document.createElement("span"); t.className = "tag"; t.textContent = "manual"; a.appendChild(document.createTextNode(" ")); a.appendChild(t); }
      var b = document.createElement("td"); b.textContent = r.since;
      var c = document.createElement("td"); c.className = "num" + (mins > LIMIT ? " over" : ""); c.textContent = mins.toFixed(1);
      tr.appendChild(a); tr.appendChild(b); tr.appendChild(c); tbody.appendChild(tr);
    });
  }
  function load() {
    fetch("/api/onbreak", { cache: "no-store" }).then(function (r) {
      if (r.status === 401) location.reload();
      var d = Date.parse(r.headers.get("Date") || ""); if (!isNaN(d)) offset = d - Date.now();
      return r.json(); })
      .then(function (j) { data = j; draw(); }).catch(function () {});
  }
  load(); setInterval(load, 15000); setInterval(draw, 5000);

  // ---- manual entry: multi-select + batch (same rules as the scan page) ----
  var selected = [], quick = [], MAX = 20;
  function ord(n) { var s = ["th", "st", "nd", "rd"], v = n % 100; return n + (s[(v - 20) % 10] || s[v] || s[0]); }
  function clock(sec) { sec = Math.max(0, Math.round(sec)); return Math.floor(sec / 60) + ":" + (sec % 60 < 10 ? "0" : "") + (sec % 60); }
  function state(p) {
    if (!p.on_break) return "working";
    return "on break · " + ord(p.break_no || 1) + " break" + (p.start ? " · " + clock((srvNow() - Date.parse(p.start)) / 1000) : "");
  }
  function pickBtn(p) {
    var b = document.createElement("button"); b.type = "button";
    var on = selected.some(function (s) { return s.id === p.id; });
    b.textContent = p.name + (p.employee_id ? " · " + p.employee_id : "") + "  (" + (on ? "selected" : state(p)) + ")";
    b.addEventListener("click", function () { add(p); });
    var li = document.createElement("li"); li.appendChild(b); return li;
  }
  function add(p) {
    if (selected.some(function (s) { return s.id === p.id; })) return;
    if (selected.length >= MAX) { $("mmsg").textContent = "Max " + MAX + " people per action."; return; }
    selected.push(p); $("msearch").value = ""; $("mresults").textContent = ""; $("msearch").focus(); drawSel(); drawQuick();
  }
  function drawSel() {
    var ul = $("mselected"); ul.textContent = "";
    selected.forEach(function (p) {
      var li = document.createElement("li"); li.className = p.on_break ? "on" : "";
      var n = document.createElement("b"); n.textContent = p.name;
      var s = document.createElement("span"); s.className = "muted"; s.textContent = " " + state(p) + " ";
      var x = document.createElement("button"); x.type = "button"; x.className = "link"; x.textContent = "✕ remove";
      x.addEventListener("click", function () { selected = selected.filter(function (q) { return q.id !== p.id; }); drawSel(); drawQuick(); });
      li.appendChild(n); li.appendChild(s); li.appendChild(x); ul.appendChild(li);
    });
    $("msel-count").textContent = selected.length;
    var o = selected.filter(function (p) { return !p.on_break; }).length, i = selected.length - o;
    $("mout").textContent = "Send to break (" + o + ")"; $("mout").disabled = !o;
    $("min").textContent = "Back to work (" + i + ")"; $("min").disabled = !i;
    $("mnote").textContent = o && i ? "Each button only acts on the people it applies to." : "";
  }
  function drawQuick() { var ul = $("mquick"); ul.textContent = ""; quick.forEach(function (p) { ul.appendChild(pickBtn(p)); }); }
  function loadQuick() { fetch("/api/sup/onbreak", { cache: "no-store" }).then(function (r) { return r.json(); }).then(function (j) { quick = j; drawQuick(); }).catch(function () {}); }
  loadQuick(); setInterval(loadQuick, 15000);
  var q = $("msearch"), t = null;
  q.addEventListener("input", function () { clearTimeout(t); t = setTimeout(search, 200); });
  function search() {
    var v = q.value.trim(), ul = $("mresults"); ul.textContent = "";
    if (v.length < 2) return;
    fetch("/api/search?q=" + encodeURIComponent(v), { cache: "no-store" }).then(function (r) { return r.json(); }).then(function (rows) {
      ul.textContent = "";
      if (!rows.length) { var li = document.createElement("li"); li.className = "muted"; li.textContent = "No active associate matches."; ul.appendChild(li); }
      rows.forEach(function (p) { ul.appendChild(pickBtn(p)); });
    });
  }
  function batch(action) {
    var ids = selected.filter(function (p) { return action === "out" ? !p.on_break : p.on_break; }).map(function (p) { return p.id; });
    if (!ids.length) return;
    fetch("/api/batch", { method: "POST", headers: { "Content-Type": "application/json", "X-CSRF": CSRF },
      body: JSON.stringify({ action: action, associate_ids: ids }) })
      .then(function (r) { if (r.status === 401) location.reload(); return r.json(); }).then(function (j) {
        var ul = $("msummary"); ul.textContent = "";
        (j.results || []).forEach(function (r) {
          var li = document.createElement("li"), txt, cls = "ok";
          if (r.result === "out") {
            txt = "\u2713 ON BREAK \u00b7 " + ord(r.break_no) + " break" + (r.extra_break ? ", not allowed (recorded)" : "");
            if (r.extra_break) cls = "bad";
            if (r.first_break_alert) { txt += " \u00b7 \u26a0 1st break was " + clock(r.first_break_alert.duration_s) + ", over by " + clock(r.first_break_alert.over_s); cls = "bad"; }
          }
          else if (r.result === "in") { txt = "✓ BACK TO WORK · " + clock(r.this_s) + (r.over_s > 0 ? (r.extra_break ? ", extra break" : ", over by " + clock(r.over_s)) : ""); if (r.over_s > 0) cls = "bad"; }
          else if (r.result === "skipped" || r.result === "debounced") { txt = (r.blocked ? "NOT RECORDED: " : "skipped: ") + r.reason; cls = r.blocked ? "bad" : "skip"; }
          else { txt = "not recorded (" + r.result + ")"; cls = "bad"; }
          li.className = cls; li.textContent = (r.name || "#" + r.associate_id) + " \u2014 " + txt;
          if (r.undo_id) {                   // undo possible for 10 minutes (B15)
            var u = document.createElement("button"); u.type = "button"; u.className = "link"; u.textContent = "Undo";
            u.addEventListener("click", function () {
              fetch("/api/undo", { method: "POST", headers: { "Content-Type": "application/json", "X-CSRF": CSRF },
                body: JSON.stringify({ undo_ids: [r.undo_id] }) }).then(function (x) { return x.json(); }).then(function (k) {
                var res = (k.results || [])[0] || {};
                u.remove();
                li.appendChild(document.createTextNode(res.result === "undone" ? " \u2014 undone" : " \u2014 can't undo: " + res.reason));
                load(); loadQuick();
              });
            });
            li.appendChild(document.createTextNode(" ")); li.appendChild(u);
          }
          ul.appendChild(li);
        });
        var done = (j.results || []).filter(function (r) { return r.result === "in" || r.result === "out"; }).map(function (r) { return r.associate_id; });
        selected = selected.filter(function (p) { return done.indexOf(p.id) < 0; });
        drawSel(); load(); loadQuick();
        $("mmsg").textContent = j.error === "too_many" ? "Max " + j.max + " people per action." : "";
      }).catch(function () { $("mmsg").textContent = "Error: not recorded."; });
  }
  $("mout").addEventListener("click", function () { batch("out"); });
  $("min").addEventListener("click", function () { batch("in"); });
  drawSel();
})();
