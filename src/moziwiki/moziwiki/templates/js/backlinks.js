(function () {
  "use strict";
  // Fills the page view's backlinks panel, on the reader's first open of it
  // and never before.
  //
  // The whole point of this file is WHEN it runs. `storage.get_backlinks()`
  // reads and parses every other page in the wiki, and on the real 113-page
  // vault that was 80.6-96.7% of a page view's wall clock -- see
  // `view_page()`'s own comment on the call and docs/SPEC.md §4.1 for the
  // curve. Moving it here does not make it cheaper; it makes the readers who
  // never open the panel stop paying for it.
  //
  // So: DO NOT make this script open the panel. That restores the old
  // appearance and moves the cost straight back onto the page load, one
  // network round-trip later, which is worse than where it started.
  //
  // Nor does this file own the no-JS story. `view_page.html` server-renders a
  // `<noscript>` link to `?backlinks=1#backlinks-panel`, which computes the
  // panel and ships it open. This script is a convenience for readers who
  // have scripting: one click instead of one navigation.
  var details = document.getElementById("backlinks-panel");
  if (!details) return;
  // It lies over the page, so it closes as a menu does.
  document.addEventListener("click", function (event) {
    if (!details.contains(event.target)) details.open = false;
  });
  details.addEventListener("keydown", function (event) {
    if (event.key !== "Escape" || !details.open) return;
    details.open = false;
    details.querySelector("summary").focus();
  });
  // Absent on a view that already HAS its backlinks -- `?backlinks=1` renders
  // the list server-side and emits no script at all -- so this is defence
  // against the template and this file drifting apart, not a live case.
  if (typeof WIKI_BACKLINKS_PATH !== "string") return;
  var list = details.querySelector("ul.backlinks");
  var status = details.querySelector(".backlinks-status");
  if (!list || !status) return;

  // Segment-by-segment, NOT one encodeURIComponent over the whole path: a
  // page path's "/" is structure and must survive. Same idiom as graph.js's
  // `hrefFor()` and the server's `urlpath` filter (`quote()`, whose default
  // `safe="/"` leaves slashes alone), so a link this script builds and the
  // server-rendered link to the same page come out byte-identical.
  function pathToUrl(prefix, path, suffix) {
    return prefix + path.split("/").map(encodeURIComponent).join("/") + suffix;
  }

  var started = false;

  // `toggle` fires on CLOSE as well as open, and `<details>` also fires one
  // for a panel parsed already-open. Both guards below matter: `!details.open`
  // drops the close events, `started` drops every open after the first.
  details.addEventListener("toggle", function () {
    if (!details.open || started) return;
    started = true;
    status.textContent = "Loading…";
    window
      .fetch(pathToUrl("/pages/", WIKI_BACKLINKS_PATH, "/backlinks"), {
        headers: { Accept: "application/json" },
      })
      .then(function (response) {
        if (!response.ok) throw new Error("HTTP " + response.status);
        return response.json();
      })
      .then(function (paths) {
        if (!Array.isArray(paths)) throw new Error("not a list");
        // `textContent` and `createElement` only. This file deliberately does
        // not become a new HTML sink: the declared set is office_preview.js
        // and editor.js (AGENTS.md's
        // `test_every_html_sink_in_the_page_scripts_is_declared`), and page
        // paths are close to unrestricted in which characters they may
        // contain -- see LocalFileStorage._normalize_rel_path.
        list.textContent = "";
        if (!paths.length) {
          var empty = document.createElement("li");
          empty.className = "empty-state";
          empty.textContent = "No backlinks.";
          list.appendChild(empty);
        }
        paths.forEach(function (path) {
          var item = document.createElement("li");
          var link = document.createElement("a");
          link.href = wikiPageUrl(path);
          link.textContent = path.replace(/\.md$/, "");
          item.appendChild(link);
          list.appendChild(item);
        });
        // Emptied, not left saying "Loading…": the list itself is now the
        // answer, and a live region that keeps announcing a finished load is
        // noise. `.backlinks-status:not(:empty)` in wiki.css is what keeps an
        // empty one from reserving space.
        status.textContent = "";
      })
      .catch(function () {
        // The reader is told, in the live region, rather than left with a
        // panel that opened onto nothing -- "silence after a heading" is
        // exactly what the server-rendered version was fixed for. And
        // `started` is released so a second open retries: the usual cause
        // here is a transient failure on ONE other page mid-scan, which the
        // next attempt may well not hit.
        started = false;
        status.textContent = "Could not load backlinks.";
      });
  });
})();
