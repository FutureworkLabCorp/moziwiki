(function () {
  // The reader's choice of light or dark, over the device's.
  //
  // It switches the `prefers-color-scheme` conditions of the loaded stylesheets
  // instead of setting an attribute that a second copy of the colours would
  // match, so a theme's own dark rules follow the choice as they are.
  var STORAGE_KEY = "wiki:color-scheme";
  var QUERY = /\(\s*prefers-color-scheme\s*:\s*(light|dark)\s*\)/gi;
  var root = document.documentElement;
  var own = new Map(); // each changed MediaList -> the text its author wrote
  var rootScheme = root.style.colorScheme; // a theme may have set one
  var applied = "";
  var chosen = "";
  var button = null;

  function read() {
    // Throws where storage is blocked: the choice then lasts for this page only.
    try {
      chosen = window.localStorage.getItem(STORAGE_KEY);
    } catch (e) {}
    return chosen === "light" || chosen === "dark" ? chosen : "";
  }

  function collect(holder) {
    var media = holder.media;
    if (media && !own.has(media) && media.mediaText.search(QUERY) >= 0) own.set(media, media.mediaText);
    if (holder.styleSheet) collect(holder.styleSheet); // an @import
    var rules;
    try {
      rules = holder.cssRules;
    } catch (e) {} // another site's stylesheet cannot be read
    Array.prototype.forEach.call(rules || [], collect);
  }

  function apply(scheme) {
    if (!scheme && !applied) return;
    applied = scheme;
    if (scheme) Array.prototype.forEach.call(document.styleSheets, collect);
    own.forEach(function (text, media) {
      media.mediaText = !scheme
        ? text
        : text.replace(QUERY, function (_, wanted) {
            return wanted.toLowerCase() === scheme ? "(min-width: 0px)" : "(max-width: 0px)";
          });
    });
    root.style.colorScheme = scheme || rootScheme;
  }

  function sync() {
    var scheme = read();
    apply(scheme);
    label(scheme);
  }

  // For what a script drew: graph.js and mermaid_init.js draw again. Do not
  // reload the page instead, as the editor may hold unsaved text.
  function redraw() {
    window.dispatchEvent(new Event("wiki:color-scheme"));
  }

  function label(scheme) {
    if (!button) return;
    button.setAttribute("data-scheme", scheme || "auto"); // wiki.css shows its icon
    button.title = "Color theme: " + (scheme || "auto");
    button.setAttribute("aria-label", button.title);
  }

  // auto, the opposite of the device's look, the device's look, auto: the first
  // click always changes what the reader sees.
  function next(scheme) {
    var device = window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
    if (!scheme) return device === "dark" ? "light" : "dark";
    return scheme === device ? "" : device;
  }

  // base.html calls this right below the button, which is hidden without scripts.
  window.wikiColorScheme = function (control) {
    button = control;
    label(read());
    button.hidden = false;
    button.addEventListener("click", function () {
      chosen = next(read());
      try {
        if (chosen) window.localStorage.setItem(STORAGE_KEY, chosen);
        else window.localStorage.removeItem(STORAGE_KEY);
      } catch (e) {}
      apply(chosen);
      label(chosen);
      redraw();
    });
  };

  apply(read());
  // The Back button can bring back a page as it was before the choice.
  window.addEventListener("pageshow", function () {
    var shown = applied;
    sync();
    if (applied !== shown) redraw();
  });
  // Browsers print dark pages without their background, so the text has to be dark.
  window.addEventListener("beforeprint", function () {
    if (read() === "dark") apply("light");
  });
  window.addEventListener("afterprint", sync);
})();
