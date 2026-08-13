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

  // suppressErrors: one malformed diagram must not abort the loop and leave
  // every later diagram on the page unrendered. mermaid leaves a failed
  // block's original source in place, which is the same graceful degrade as
  // the no-JS path above.
  mermaid.run({ nodes: nodes, suppressErrors: true });
})();
