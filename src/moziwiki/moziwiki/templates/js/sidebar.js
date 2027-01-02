(function restore() {
  // Persists which sidebar folders the reader collapsed, across navigations.
  //
  // The sidebar is server-rendered fresh on every request (see base.html),
  // and `plugin/PageTree.py` emits every folder as `<details open>`
  // -- so without this, collapsing a folder lasted exactly until the next
  // link click. That's the correct DEFAULT (it keeps every page reachable
  // with JS off, which is why the markup says `open` rather than relying on
  // a script to expand anything), but it made the collapse affordance
  // useless as navigation on a wiki with more than a couple of folders.
  //
  // Only COLLAPSED folder paths are stored, never the expanded ones: that
  // matches the markup's default, so a folder added to the wiki later shows
  // up open rather than inheriting some stale "not in my saved list" state.
  var STORAGE_KEY = "wiki:sidebar:collapsed";

  var nav = document.querySelector("nav.sidebar");
  if (!nav) {
    // A theme may put the list further down, which is not parsed yet.
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", restore);
    return;
  }
  // The list of pages is folded until the reader opens it, and then stays open
  // on the next screens too.
  var pages = nav.querySelector(".sidebar-pages");
  if (pages) {
    try {
      if (window.localStorage.getItem("wiki:sidebar:pages") === "open") pages.open = true;
    } catch (e) {}
    pages.addEventListener("toggle", function () {
      try {
        window.localStorage.setItem("wiki:sidebar:pages", pages.open ? "open" : "");
      } catch (e) {}
      if (pages.open) reveal();
    });
  }

  // The list scrolls by itself, so bring the page being shown into it. Not
  // scrollIntoView(), which would scroll the whole page as well.
  function reveal() {
    var list = nav.querySelector(".sidebar-pages > .sidebar-tree"); // not the finder's results
    var shown = nav.querySelector("a.active");
    if (!list || !shown) return;
    var box = list.getBoundingClientRect();
    var row = shown.getBoundingClientRect();
    if (row.bottom > box.bottom) list.scrollTop += row.top - box.top - box.height / 2;
  }

  // `data-folder` carries the full slash-joined folder path, not just the
  // segment shown in the `<summary>` -- two folders can share a leaf name at
  // different depths ("notes/2026" and "archive/2026").
  var folders = nav.querySelectorAll("details[data-folder]");
  // Also the guard that keeps the prune below from wiping the saved state on
  // the sidebar's error/empty renders, which have no `<details>` at all.
  if (!folders.length) {
    reveal();
    return;
  }

  function read() {
    // localStorage access itself throws in Safari private mode and under a
    // "block third-party cookies"-style policy in an iframe -- not just the
    // writes. A reader with storage unavailable gets the plain
    // always-expanded sidebar, which is the pre-existing behavior.
    try {
      var parsed = JSON.parse(window.localStorage.getItem(STORAGE_KEY));
      return Array.isArray(parsed) ? parsed : [];
    } catch (e) {
      return [];
    }
  }

  function write(paths) {
    try {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(paths));
    } catch (e) {
      // Storage unavailable or over quota: the collapse still works for this
      // page view, it just won't survive the next navigation.
    }
  }

  var collapsed = Object.create(null);
  read().forEach(function (path) {
    collapsed[path] = true;
  });

  var live = Object.create(null);
  var i, path;
  for (i = 0; i < folders.length; i++) {
    path = folders[i].getAttribute("data-folder");
    live[path] = true;
    if (collapsed[path]) folders[i].open = false;
  }

  // Drop entries for folders that no longer exist (renamed, deleted, or last
  // page moved out). Safe to do from any screen because the sidebar lists the
  // same pages on each, not the current view's subset -- so "absent from this
  // render" means "gone", or past the list's end, where nobody can fold it.
  var kept = Object.keys(collapsed).filter(function (p) {
    return live[p];
  });
  if (kept.length !== Object.keys(collapsed).length) write(kept);

  // A saved collapse must not hide the page the reader is actually on -- they
  // can arrive inside a collapsed folder from a wikilink, a backlink, the
  // graph, or a bookmark, and a sidebar with no visible "you are here" row
  // reads as broken. Expanding is deliberately NOT written back to storage:
  // it's a reveal for this page view, and the folder stays collapsed again
  // once they navigate elsewhere. The list around the folders is not one of
  // them: it opens only when asked to.
  var active = nav.querySelector("a.active");
  var el = active && active.parentNode;
  while (el && el !== nav && el !== pages) {
    if (el.tagName === "DETAILS") el.open = true;
    el = el.parentNode;
  }

  reveal();

  // `toggle` does not fire only for reader clicks: browsers also fire one for
  // every `<details>` that was parsed already-open, plus one for each state
  // this script just set above. Saving those would defeat both of the passes
  // above -- the parse-time burst records every folder as expanded, wiping the
  // whole saved set on load, and the active-page reveal permanently erases the
  // reader's collapse for that folder the first time they follow a link into
  // it. So snapshot the state THIS script believes in, and let the first
  // toggle per folder settle against it instead of being saved.
  var known = Object.create(null);
  for (i = 0; i < folders.length; i++) {
    known[folders[i].getAttribute("data-folder")] = folders[i].open;
  }

  // Capture phase, because `toggle` does NOT bubble -- a plain listener on
  // `nav` would never fire. One delegated listener rather than one per
  // `<details>` keeps this O(1) on a wiki with a deep tree.
  nav.addEventListener(
    "toggle",
    function (event) {
      var details = event.target;
      if (!details || details.tagName !== "DETAILS") return;
      var folder = details.getAttribute("data-folder");
      if (!folder) return;
      // Cleared on the FIRST toggle either way, matching or not: a browser
      // that fires no parse-time toggle at all would otherwise leave the
      // entry sitting there and swallow a real click later on -- the reader's
      // second click, the one returning a folder to its load-time state.
      var expected = known[folder];
      delete known[folder];
      if (details.open === expected) return;
      if (details.open) delete collapsed[folder];
      else collapsed[folder] = true;
      write(Object.keys(collapsed));
    },
    true
  );
})();
