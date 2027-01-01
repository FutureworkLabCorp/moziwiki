// Two callers now, which is why the body below is a named function on
// `window` rather than the bare IIFE it was. The page view runs it once at
// load (the self-call at the bottom, which is what this file always did);
// the editor's live preview re-runs it after every render, because each
// render replaces the pane's contents with fresh nodes.
//
// A function and not a second copy of this file's configuration, for the
// reason this codebase keeps re-learning about constants: `theme`,
// `fontFamily` and above all `securityLevel: "strict"` are one decision, and
// a decision spelled in two files is re-made in one. The editor calls this.
(function () {
  // The theme `initialize()` was last given. It is configuration, so it runs
  // again only when that changes, not once per render.
  var configured = null;
  // Each drawn `<pre>` -> its diagram source, which mermaid replaces.
  var sources = new WeakMap();
  var shown = null;

  // `root` defaults to the page view's own `#page-content` -- the argument
  // exists for the editor's preview pane, which is a different element
  // holding the same server-rendered fragment.
  window.wikiRenderMermaid = function (root) {
    // Scoped to that element, never `document`: the same finding that moved
    // KaTeX off an unscoped `document.body` scan (round 28, see
    // templates/katex_head.html). This app has no auth and page paths are
    // near-unrestricted, so anything that scans the whole document also scans
    // the sidebar's list of every page name in the wiki. The scope element is
    // the one that can hold a `<pre class="mermaid">` this server rendered.
    var scope = root || document.getElementById("page-content");
    if (!scope) return;
    var nodes = scope.querySelectorAll("pre.mermaid");
    if (!nodes.length) return;
    // On the page view the bundle is loaded with `defer` and this script runs
    // from DOMContentLoaded, so it has executed by now; the editor injects it
    // and only calls this from the load handler. Either way a blocked/failed
    // request is a real state (3.5 MB over a bad connection), and the correct
    // outcome there is "the diagram source stays readable", not a TypeError
    // that also kills anything added to this file later. Returning here also
    // means the editor's first preview containing a diagram renders its
    // source rather than throwing while the bundle is still in flight.
    if (typeof mermaid === "undefined") return;

    // The reader's choice, which color_scheme.js puts here, or the device's.
    // Not subscribed to the media query: matching the same trade-off graph.js
    // documents for its own `cssVar` colors, an OS theme flip needs a reload.
    var chosen = document.documentElement.style.colorScheme;
    var dark = chosen === "light" || chosen === "dark"
      ? chosen === "dark"
      : window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
    var theme = dark ? "dark" : "default";
    if (configured !== theme) {
      configured = theme;
      mermaid.initialize({
        // `run()` is called explicitly below so the node set can be scoped; the
        // default auto-scan would take the whole document.
        startOnLoad: false,
        theme: theme,
        // Explicit, not left to mermaid's default: diagram text is
        // author-controlled and this app has no real auth (render.py's own
        // comments), so HTML labels and click-handler directives must stay
        // sanitized. "strict" is mermaid's default today -- pinning it here means
        // a future default change cannot quietly turn page content into markup.
        securityLevel: "strict",
        // Match the page's own body font instead of mermaid's built-in stack, so
        // a diagram's labels don't read as a different document. Mirrors
        // wiki.css's `--sans` intent; the value is duplicated rather than read
        // from CSS because mermaid wants a plain font-family string.
        fontFamily: 'Pretendard, Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif',
      });
    }

    // suppressErrors: run() resolves instead of rejecting when a diagram
    // fails, so a bad fence can't produce an unhandled rejection in the
    // console of every reader who opens the page.
    //
    // That is ALL it buys, corrected in round 47 against the vendored bundle
    // -- this comment used to claim two stronger guarantees, and neither
    // holds. (1) "one malformed diagram must not abort the loop": mermaid's
    // own runThrowsErrors() wraps only the per-node RENDER in try/catch; the
    // `detectInit()` call just before it is outside, so a fence carrying an
    // `%%{init: ...}%%` directive on an unrecognized diagram type throws
    // UnknownDiagramError straight out of the loop and every LATER
    // `pre.mermaid` is left untouched -- and suppressErrors is exactly what
    // makes that silent. (2) "mermaid leaves a failed block's original source
    // in place": mermaid clears the target element (`r.innerHTML = ""`) at
    // the top of render, before parsing, and on a parse error draws its
    // "Syntax error in text" graphic there instead -- the source is gone. The
    // no-JS path above really does keep the source; a FAILED render does not.
    //
    // Left as one call deliberately: the per-node fix (looping and calling
    // run({ nodes: [n], suppressErrors: true }) once each) would make a
    // detectInit throw cost only its own diagram, at the price of turning one
    // pass over the page into N. Worth doing if this ever bites for real; the
    // comment is what was wrong, not the call.
    shown = scope;
    nodes.forEach(function (node) {
      if (!node.hasAttribute("data-processed")) sources.set(node, node.textContent);
    });
    mermaid.run({ nodes: nodes, suppressErrors: true });
  };

  window.addEventListener("wiki:color-scheme", function () {
    if (!shown) return;
    shown.querySelectorAll("pre.mermaid[data-processed]").forEach(function (node) {
      node.textContent = sources.get(node);
      node.removeAttribute("data-processed"); // or mermaid skips it
    });
    window.wikiRenderMermaid(shown);
  });

  // What this file has always done, unchanged: scan `#page-content` once at
  // load. On the edit page it is a no-op -- the preview pane is empty at load,
  // so the `nodes.length` guard returns before anything else runs.
  window.wikiRenderMermaid();
})();
