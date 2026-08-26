(function () {
  // Scoped to `#page-content`, never `document`: the same finding that moved
  // KaTeX off an unscoped `document.body` scan (round 28, see
  // templates/katex_head.html). This app has no auth and page paths are
  // near-unrestricted, so anything that scans the whole document also scans
  // the sidebar's list of every page name in the wiki. `#page-content` is the
  // one element that can hold a `<pre class="mermaid">` this server rendered.
  var nodes = document.querySelectorAll("#page-content pre.mermaid");
  if (!nodes.length) return;
  // The bundle is loaded with `defer` and this script runs from
  // DOMContentLoaded, so it has executed by now -- but a blocked/failed
  // request is a real state (3.5 MB over a bad connection), and the correct
  // outcome there is "the diagram source stays readable", not a TypeError
  // that also kills anything added to this file later.
  if (typeof mermaid === "undefined") return;

  // Read once at load rather than subscribing to the media query: matching
  // the same trade-off graph.js documents for its own `cssVar` colors --
  // theme changes need a reload, which is acceptable, and re-rendering every
  // diagram on an OS theme flip is not worth the complexity.
  var dark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;

  mermaid.initialize({
    // `run()` is called explicitly below so the node set can be scoped; the
    // default auto-scan would take the whole document.
    startOnLoad: false,
    theme: dark ? "dark" : "default",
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
  mermaid.run({ nodes: nodes, suppressErrors: true });
})();
