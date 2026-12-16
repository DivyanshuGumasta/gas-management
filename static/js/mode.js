// One global mode switch. Normal shows normal records; Internal shows the full combined ledger.
(function () {
  const KEY = "agni_record_mode";
  function current() {
    try { return localStorage.getItem(KEY) === "internal" ? "internal" : "normal"; }
    catch (_) { return "normal"; }
  }
  function paint() {
    const button = document.getElementById("agni-mode-toggle");
    if (!button) return;
    const on = current() === "internal";
    button.classList.toggle("is-internal", on);
    button.setAttribute("aria-pressed", on ? "true" : "false");
    button.innerHTML = '<i data-icon="layers"></i><span>' + (on ? "Internal · All" : "Normal") + '</span>';
    if (window.Icons) Icons.render(button);
  }
  window.AgniMode = { current, isInternal: () => current() === "internal" };
  document.addEventListener("DOMContentLoaded", () => {
    paint();
    const button = document.getElementById("agni-mode-toggle");
    if (button) button.addEventListener("click", () => {
      const next = current() === "internal" ? "normal" : "internal";
      try { localStorage.setItem(KEY, next); } catch (_) {}
      location.reload();
    });
  });
})();
