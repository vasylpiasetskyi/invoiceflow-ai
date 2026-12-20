// Light or dark theme. Loaded in <head> without defer, so the class is set before the
// first paint and a dark page never flashes white. A choice made with the switch is kept
// in this browser; until then the page follows the system setting.
(function () {
  "use strict";
  var KEY = "theme";
  var root = document.documentElement;
  var system = window.matchMedia("(prefers-color-scheme: dark)");

  function stored() {
    try {
      var value = localStorage.getItem(KEY);
      return value === "dark" || value === "light" ? value : null;
    } catch (error) {
      return null; // storage blocked: follow the system
    }
  }

  function apply(dark) {
    root.classList.toggle("dark", dark);
    var buttons = document.querySelectorAll("[data-theme-toggle]");
    for (var i = 0; i < buttons.length; i++) {
      buttons[i].setAttribute("aria-pressed", dark ? "true" : "false");
    }
  }

  var choice = stored();
  apply(choice ? choice === "dark" : system.matches);

  system.addEventListener("change", function (event) {
    if (!stored()) apply(event.matches);
  });

  document.addEventListener("DOMContentLoaded", function () {
    apply(root.classList.contains("dark"));
  });

  document.addEventListener("click", function (event) {
    var button = event.target.closest && event.target.closest("[data-theme-toggle]");
    if (!button) return;
    var dark = !root.classList.contains("dark");
    apply(dark);
    try {
      localStorage.setItem(KEY, dark ? "dark" : "light");
    } catch (error) {
      // the choice lasts for this page only
    }
  });
})();
