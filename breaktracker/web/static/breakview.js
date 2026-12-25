// Pure helpers for the live "in the break room" panel (unit-tested in headless Chromium).
window.BTView = (function () {
  "use strict";
  function pad(n) { return (n < 10 ? "0" : "") + n; }
  // elapsed time as mm:ss (minutes keep counting past 59, e.g. 61:05)
  function fmtElapsed(ms) {
    if (!(ms > 0)) ms = 0;
    var s = Math.floor(ms / 1000);
    return pad(Math.floor(s / 60)) + ":" + pad(s % 60);
  }
  // green under warn, amber from warn up to the limit, red over the limit
  function level(ms, warnMin, limitMin) {
    var m = ms / 60000;
    return m > limitMin ? "red" : (m >= warnMin ? "amber" : "green");
  }
  // how to fit n people: 1 column large, 2 columns, 2 columns small, then "+N more"
  function layout(n, max) {
    max = max || 20;
    if (n <= 6) return { cols: 1, size: "l", shown: n, more: 0 };
    if (n <= 12) return { cols: 2, size: "m", shown: n, more: 0 };
    if (n <= max) return { cols: 2, size: "s", shown: n, more: 0 };
    return { cols: 2, size: "s", shown: max - 1, more: n - (max - 1) };
  }
  // longest on break first (earliest start); ties by name
  function sortLongest(people) {
    return people.slice().sort(function (a, b) {
      return (Date.parse(a.start) - Date.parse(b.start)) || (a.name < b.name ? -1 : a.name > b.name ? 1 : 0);
    });
  }
  function ordinal(n) {
    var s = ["th", "st", "nd", "rd"], v = n % 100;
    return n + (s[(v - 20) % 10] || s[v] || s[0]);
  }
  // seconds as M:SS (allowance figures: 20:00, 7:30, 0:05)
  function fmtClock(sec) {
    sec = Math.max(0, Math.round(sec));
    return Math.floor(sec / 60) + ":" + pad(sec % 60);
  }
  // Rule (IT 11-20, final): 2 SEPARATE breaks of 10 min; nothing carries over between breaks.
  // Colours for THIS break only: green under break_warn_s (8 min), amber 8-10, BRIGHT RED ("hot") past break_s
  // (10 min) or on a 3rd+ break. No remaining-time countdown is ever shown (no bank to plan around).
  // R: {break_s, breaks_per_shift, break_warn_s}
  function breakState(runMs, breakNo, R) {
    var run = Math.max(0, runMs / 1000), extra = breakNo > R.breaks_per_shift;
    var over = extra ? run : run - R.break_s, bw = R.break_warn_s != null ? R.break_warn_s : 480;
    var level = (extra || over > 0) ? "hot" : (run >= bw ? "amber" : "green");
    return {
      level: level, over_s: Math.max(0, over), extra: extra,
      label: extra ? ordinal(breakNo) + " break, not allowed" : ordinal(breakNo) + " break",
      overText: extra ? "+" + fmtClock(run) + " not allowed" : (over > 0 ? "+" + fmtClock(over) + " over " + Math.round(R.break_s / 60) : "")
    };
  }
  return { fmtElapsed: fmtElapsed, level: level, layout: layout, sortLongest: sortLongest,
           ordinal: ordinal, fmtClock: fmtClock, breakState: breakState };
})();
