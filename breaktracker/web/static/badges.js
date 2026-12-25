// Mark these badges as printed after the browser's print dialog closes (admin only, CSRF-protected).
(function () {
  var bar = document.getElementById("bar"), ids = bar.dataset.ids, done = false;
  if (!ids) return;
  window.addEventListener("afterprint", function () {
    if (done) return; done = true;
    fetch("/admin/badges/printed", { method: "POST", headers: { "Content-Type": "application/json",
      "X-CSRF": document.querySelector('meta[name="csrf"]').content }, body: JSON.stringify({ ids: ids }) })
      .then(function (r) { return r.json(); })
      .then(function (j) { document.getElementById("printed-msg").textContent = j.marked + " badge(s) marked as printed."; });
  });
})();
