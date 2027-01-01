
(function () {
  const container = document.getElementById("graph-cy");
  if (!container) return;

  const cssVar = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  // Resolved at load and when the reader picks light or dark, not re-read per
  // style computation (Cytoscape warns function-valued style properties carry
  // real per-frame cost) -- the trade-off is these colors don't live-update on
  // an OS theme flip without a page reload, same as the rest of this page's
  // inline SVG/JS already implicitly assumed.
  const readColors = () => ({
    accent: cssVar("--accent"),
    inkDim: cssVar("--ink-dim"),
    del: cssVar("--del"),
    rule: cssVar("--rule"),
    bgRaised: cssVar("--bg-raised"),
  });

  function hrefFor(node) {
    const kind = node.data("kind");
    if (kind === "tag") {
      // Segment-by-segment encodeURIComponent (NOT one encodeURIComponent
      // over the whole tag name, which would turn a literal "/" into
      // "%2F"), mirroring the page-path branch below and render.py's own
      // render_tag() (quote(tag), whose default safe="/" leaves slashes
      // alone). The point is that a hierarchical tag node's link comes out
      // byte-identical to the server-rendered one for the same tag, and
      // stays readable -- NOT that a %2F would break: corrected in round
      // 47 (measured), an earlier version of this comment claimed the
      // /tags/{tag:path} route "doesn't decode" a %2F back into a
      // separator and that such a link 404'd. uvicorn unquotes the request
      // target before Starlette routes it, so /tags/project%2Fsub and
      // /tags/project/sub are the same request; and tag_view() has no 404
      // path for a tag at all (the tag is only a set-membership test
      // against extract_tags()), so the worst it could ever have produced
      // is an empty "No pages tagged." listing.
      return "/tags/" + node.data("tagName").split("/").map(encodeURIComponent).join("/");
    }
    // Unresolved-link targets are raw, unnormalized wikilink text (see
    // storage/local.py's get_link_graph) -- may or may not already end in
    // ".md" (e.g. a literal `[[Missing.md]]`). Mirrors render.py's
    // unresolved_page_href() normalization (check first, don't
    // unconditionally append) -- found auditing this: this second,
    // independent href-construction site had reintroduced the exact
    // double-".md" bug that helper was written to fix.
    //
    // toLowerCase().endsWith(".md"), NOT a bare .endsWith(".md") -- the
    // `path` value here already went through markup.normalize_wikilink_target()
    // server-side (storage/local.py's get_link_graph), which checks
    // case-INsensitively (`target.lower().endswith(".md")`) specifically so
    // a target like "Weird.MD" is left unchanged rather than becoming
    // "Weird.MD.md" (see tests/test_markup.py's own
    // test_normalize_wikilink_target_md_suffix_check_is_case_insensitive).
    // This JS re-derivation used to only replicate the "check first" half
    // of that fix, not the case-insensitivity half: for path="Weird.MD",
    // the bare `.endsWith(".md")` is false (case mismatch), so it appended
    // a second suffix -> "/wiki/Weird.MD.md" -- a different, wrong URL from
    // the "/wiki/Weird.MD" both the rendered page's own wikilink and this
    // same graph page's own keyboard-accessible fallback list produce for
    // the identical node (found auditing this in round 17).
    let path = node.data("path");
    if (kind === "unresolved" && !path.toLowerCase().endsWith(".md")) path += ".md";
    return wikiPageUrl(path);
  }

  const linkDegree = new Map();
  GRAPH_DATA.nodes.concat(GRAPH_DATA.unresolved).forEach((id) => linkDegree.set(id, 0));
  GRAPH_DATA.edges.forEach((e) => {
    linkDegree.set(e.source, (linkDegree.get(e.source) || 0) + 1);
    linkDegree.set(e.target, (linkDegree.get(e.target) || 0) + 1);
  });
  const maxDegree = Math.max(1, ...linkDegree.values());

  // Cytoscape.js elements (nodes AND edges) share ONE flat id namespace, but
  // the raw text these ids are built from doesn't: a page path, an
  // unresolved wikilink's literal target text, and a tag name are three
  // independently-attacker/author-controlled strings with no shared
  // charset restriction between them. Before this prefixing, a tag node
  // used a bare "tag:" + name id while page/unresolved nodes used their
  // raw text as-is -- so a page containing `[[tag:demo]]` (a perfectly
  // legal wikilink target) collided with an actual `#demo` tag's node id,
  // and cy.add() silently no-ops on a duplicate id, dropping one node and
  // misrouting clicks on the other. Giving every category its own
  // mandatory prefix ("page:"/"unresolved:"/"tag:") makes collision
  // provably impossible instead of merely unlikely: the three prefixes
  // start with different characters, so a full id string built under one
  // prefix can never equal one built under another, regardless of what the
  // author-controlled remainder contains. The original unprefixed text is
  // kept in a separate `path`/`tagName` data field (see hrefFor above) so
  // nothing needs to parse/strip the prefix back off.
  const nodeIdSet = new Set(GRAPH_DATA.nodes);
  const pageEls = GRAPH_DATA.nodes.map((id) => ({
    data: { id: "page:" + id, label: id.replace(/\.md$/, ""), kind: "page", linkDegree: linkDegree.get(id), path: id },
  }));
  const unresolvedEls = GRAPH_DATA.unresolved.map((id) => ({
    data: { id: "unresolved:" + id, label: id.replace(/\.md$/, ""), kind: "unresolved", linkDegree: linkDegree.get(id), path: id },
  }));
  const linkEdgeEls = GRAPH_DATA.edges.map((e, i) => ({
    data: {
      id: "link-" + i,
      // e.source is always a real page (an edge is only ever recorded
      // starting from a page that contains the wikilink -- see
      // storage.get_link_graph); e.target may resolve to a real page or
      // stay unresolved, hence the lookup.
      source: "page:" + e.source,
      target: (nodeIdSet.has(e.target) ? "page:" : "unresolved:") + e.target,
      kind: "link",
    },
  }));

  let tagEls = null; // built lazily -- see showTagsCheckbox below
  function buildTagEls() {
    const seen = new Set();
    const els = [];
    let tagLinkIndex = 0;
    Object.entries(GRAPH_DATA.page_tags).forEach(([page, tags]) => {
      tags.forEach((tag) => {
        const tagId = "tag:" + tag;
        if (!seen.has(tagId)) {
          seen.add(tagId);
          els.push({ data: { id: tagId, label: "#" + tag, kind: "tag", tagName: tag } });
        }
        // "tag-link-" + an incrementing counter, not "tag-" + page + "-" +
        // tag: bare string concatenation with no delimiter-escaping let
        // two distinct (page, tag) pairs collide on the same id whenever
        // one's page name + tag happened to overlap with another's (e.g.
        // page "a.md" + tag "b.md-c" produces the identical string as page
        // "a.md-b.md" + tag "c") -- the exact node-id collision class this
        // file's own page:/unresolved:/tag: prefixing already fixed
        // elsewhere (see the comment above pageEls), just not applied to
        // this edge id. cy.add() silently drops whichever element loses
        // the collision (found auditing this). An edge's id is never read
        // back by anything here, so a plain unique counter is sufficient
        // and avoids the whole class of collision by construction, the
        // same way linkEdgeEls' "link-" + i ids already do below.
        els.push({
          data: { id: "tag-link-" + tagLinkIndex++, source: "page:" + page, target: tagId, kind: "tag-link" },
        });
      });
    });
    return els;
  }

  const graphStyle = (COLOR) => [
    {
      selector: "node",
      style: {
        "background-color": COLOR.accent,
        label: "data(label)",
        "font-family": '"SF Mono", "JetBrains Mono", ui-monospace, monospace',
        "font-size": 9,
        color: COLOR.inkDim,
        "text-valign": "bottom",
        "text-margin-y": 4,
        width: "mapData(linkDegree, 0, " + maxDegree + ", 14, 46)",
        height: "mapData(linkDegree, 0, " + maxDegree + ", 14, 46)",
      },
    },
    {
      selector: 'node[kind = "unresolved"]',
      style: {
        "background-color": COLOR.bgRaised,
        "border-width": 1.6,
        "border-style": "dashed",
        "border-color": COLOR.del,
        color: COLOR.del,
        width: 12,
        height: 12,
      },
    },
    {
      selector: 'node[kind = "tag"]',
      style: {
        shape: "diamond",
        "background-color": COLOR.inkDim,
        width: 16,
        height: 16,
        "font-size": 8.5,
      },
    },
    {
      selector: "edge",
      style: {
        width: 1,
        "line-color": COLOR.rule,
        "curve-style": "haystack",
        "target-arrow-shape": "none",
      },
    },
    {
      selector: 'edge[kind = "tag-link"]',
      style: { "line-style": "dashed", width: 0.8, opacity: 0.55 },
    },
    { selector: ".graph-dim", style: { opacity: 0.15 } },
  ];

  const cy = cytoscape({
    container: container,
    elements: pageEls.concat(unresolvedEls, linkEdgeEls),
    style: graphStyle(readColors()),
  });
  window.addEventListener("wiki:color-scheme", () => cy.style(graphStyle(readColors())));

  cy.on("tap", "node", (evt) => {
    window.location.href = hrefFor(evt.target);
  });

  // -- controls --------------------------------------------------------------

  const searchInput = document.getElementById("graph-search");
  const showTagsCheckbox = document.getElementById("graph-show-tags");
  const hideOrphansCheckbox = document.getElementById("graph-hide-orphans");
  const repelSlider = document.getElementById("graph-repel");
  const linkDistSlider = document.getElementById("graph-link-dist");
  const depthControl = document.getElementById("graph-depth-control");
  const depthValueEl = document.getElementById("graph-depth-value");
  const depthDownBtn = document.getElementById("graph-depth-down");
  const depthUpBtn = document.getElementById("graph-depth-up");
  const fitBtn = document.getElementById("graph-fit");

  let depth = GRAPH_DATA.depth;
  let focusSet = null; // null = no local-graph filter, show everything
  // The focus/root node's OWN element id (or null when there's no active
  // local-graph focus at all) -- found auditing this in round 42.
  // Mirrors computeFocusSet()'s own id-reconstruction below exactly
  // (same category-prefix reasoning, see that function's own comment):
  // GRAPH_DATA.focus never changes after the page loads (it's set once,
  // server-side, from graph_view()'s own `?focus=` query param), so this
  // only needs computing once, not recomputed on every refreshVisibility()
  // call the way focusSet itself is (that one legitimately changes when
  // the depth control adjusts how far the BFS radius reaches).
  const focusRootId = GRAPH_DATA.focus
    ? (nodeIdSet.has(GRAPH_DATA.focus) ? "page:" : "unresolved:") + GRAPH_DATA.focus
    : null;

  function computeFocusSet() {
    if (!GRAPH_DATA.focus) return null;
    // GRAPH_DATA.focus is the bare page path or unresolved-target text (see
    // graph_view() below) -- reapply the same category prefix used when
    // the node elements were built above, per the id-collision comment.
    const focusId = (nodeIdSet.has(GRAPH_DATA.focus) ? "page:" : "unresolved:") + GRAPH_DATA.focus;
    const root = cy.getElementById(focusId);
    if (root.empty()) return null;
    const visited = new Set([root.id()]);
    let frontier = [root];
    for (let d = 0; d < depth; d++) {
      const next = [];
      frontier.forEach((n) => {
        n.connectedEdges('[kind = "link"]').forEach((e) => {
          const other = e.source().id() === n.id() ? e.target() : e.source();
          if (!visited.has(other.id())) {
            visited.add(other.id());
            next.push(other);
          }
        });
      });
      frontier = next;
    }
    return visited;
  }

  function refreshVisibility() {
    const q = searchInput.value.trim().toLowerCase();
    cy.batch(() => {
      // Pages/unresolved-links first, tag nodes second (deliberately two
      // passes, not one `cy.nodes().forEach`): a tag node's own visibility
      // depends on whether any page it's attached to survived the
      // focus/orphan filters below, so those filters have to already be
      // applied and reflected in .style("display") before the tag pass
      // reads it (see the tag branch's `hasVisiblePage` check).
      cy.nodes('[kind != "tag"]').forEach((n) => {
        let hidden = false;
        if (focusSet && !focusSet.has(n.id())) hidden = true;
        // `n.id() !== focusRootId` -- found auditing this in round 42:
        // without this exemption, viewing the LOCAL graph around a page
        // that itself has zero link-degree (no incoming/outgoing
        // wikilinks -- only tags, or a truly isolated page) and toggling
        // "Hide orphans" hid the FOCUS node itself, since this check ran
        // unconditionally after the focus-set check above with no
        // awareness that the root/focus node is never meant to be
        // treated as an ordinary orphan -- leaving both the Cytoscape
        // canvas and its keyboard-accessible fallback list
        // (syncFallbackListVisibility() mirrors canvas display 1:1)
        // completely empty, while the "Local graph around X" banner and
        // depth control still rendered as if a graph were present.
        if (!hidden && hideOrphansCheckbox.checked && n.id() !== focusRootId && n.data("linkDegree") === 0) {
          hidden = true;
        }
        n.style("display", hidden ? "none" : "element");
        const dim = !hidden && q.length > 0 && !n.data("label").toLowerCase().includes(q);
        n.toggleClass("graph-dim", dim);
      });
      cy.nodes('[kind = "tag"]').forEach((n) => {
        // A tag is only worth showing if tags are toggled on AND at least
        // one page it's attached to is itself visible -- otherwise (found
        // auditing this) a tag whose every tagged page fell outside the
        // local-graph focus radius, or got hidden by "Hide orphans",
        // rendered as a disconnected floating diamond with no visible
        // edges, since this branch used to only ever check
        // showTagsCheckbox and never consulted focusSet/hideOrphans at all.
        let hidden = !showTagsCheckbox.checked;
        if (!hidden) {
          const hasVisiblePage = n.connectedEdges('[kind = "tag-link"]').some(
            (e) => (e.source().id() === n.id() ? e.target() : e.source()).style("display") !== "none",
          );
          if (!hasVisiblePage) hidden = true;
        }
        n.style("display", hidden ? "none" : "element");
        const dim = !hidden && q.length > 0 && !n.data("label").toLowerCase().includes(q);
        n.toggleClass("graph-dim", dim);
      });
      cy.edges().forEach((e) => {
        let hidden = e.source().style("display") === "none" || e.target().style("display") === "none";
        if (!hidden && e.data("kind") === "tag-link") hidden = !showTagsCheckbox.checked;
        e.style("display", hidden ? "none" : "element");
        e.toggleClass("graph-dim", !hidden && (e.source().hasClass("graph-dim") || e.target().hasClass("graph-dim")));
      });
    });
    syncFallbackListVisibility();
  }

  function syncFallbackListVisibility() {
    // Keeps the keyboard-/screen-reader-accessible `<details
    // class="graph-fallback-list">` list (_macros.html's own
    // `graph_fallback` macro, over the rows routers/views.py's
    // _graph_fallback_rows() builds) in sync with whatever the canvas
    // itself currently shows -- found auditing this in round 25. That
    // list used to be rendered ONCE, server-side, reflecting only the
    // depth clamped at page-LOAD time; nothing re-rendered it when the
    // Depth +/- buttons (fully keyboard-operable, and the only
    // information channel this app gives keyboard-only/screen-reader
    // users at all, since the canvas is `role="img"` with no keyboard
    // equivalent) changed the canvas's own local-graph scope -- the list
    // just silently went stale, showing a different neighborhood than
    // what the (invisible-to-them) canvas was now scoped to.
    //
    // Each fallback-list `<li>` carries a `data-node` attribute holding
    // the EXACT SAME id this file's own cytoscape elements use
    // (`"page:"`/`"unresolved:"`/`"tag:"`-prefixed, see the node-building
    // code above) -- so this reuses cytoscape's own `.style("display")`
    // (just set by refreshVisibility() above, for every reason it can
    // change: depth, Hide-orphans, Show-tags) as the ONE source of truth
    // for what's currently visible, instead of a second, independent
    // reimplementation of the BFS/filtering logic in JS -- the exact
    // "second reimplementation went stale" failure class this file's own
    // href-building code was already rewritten once to avoid (see
    // unresolved_page_href()'s docstring).
    //
    // The search box is the one exception to "reuse the canvas's own
    // .style('display') as the sole source of truth" above -- found
    // auditing this in round 26. Typing in #graph-search only ever DIMS
    // non-matching canvas nodes/edges (`graph-dim`, an opacity-only CSS
    // class -- see the `dim`/`toggleClass("graph-dim", ...)` lines above),
    // never touches `.style("display")`, by deliberate design: dimming
    // (not hiding) lets a sighted mouse user still see and click a
    // non-matching node if they want to, matching Obsidian's own graph
    // filter behavior (see this file's module docstring). That design is
    // right for the canvas, but it meant search had ZERO effect on this
    // list: a keyboard-only/screen-reader user -- who by definition can't
    // perceive the canvas at all and relies on this list as their ONLY
    // way to browse the graph's contents -- got a fully operable, labeled
    // search input that did visibly nothing for them, while every other
    // control (Depth, Hide orphans, Show tags) correctly narrowed this
    // list down. "Dim" has no accessible-list equivalent (there's no
    // partial/faded state for a screen reader to announce), so a
    // non-matching `<li>` is actually HIDDEN here -- the same "narrow the
    // list down to matches" behavior a search/filter control is normally
    // expected to have, and the closest accessible equivalent to what
    // sighted canvas users already get.
    //
    // Matched against the cytoscape element's own `label` data field
    // (`el.data("label")`), NOT `li.textContent` -- found auditing this
    // in round 32. For a PAGE node, `label` has its ".md" suffix stripped
    // (see the `pageEls` construction above: `label: id.replace(/\.md$/,
    // "")`), but this `<li>`'s own link text (_macros.html's `page_link`
    // macro) is the FULL path INCLUDING ".md" -- so the two
    // sides used to compare a query against different underlying text
    // for the very same node. Concrete repro this fix closes: with only
    // `hello.md` present, typing "hello.md" (the name shown everywhere
    // else in this app -- sidebar, page list, backlinks) into the search
    // box DIMMED it on the canvas (`"hello".includes("hello.md")` is
    // false) while the fallback list wrongly kept it visible
    // (`"hello.md".includes("hello.md")` is true) -- the two halves of
    // the same feature disagreeing about which pages match an identical
    // query, for the identical node, on the identical page load. Reusing
    // `el.data("label")` -- the exact value the canvas's own
    // `refreshVisibility()` above already compares `q` against -- keeps
    // both sides provably in sync by construction, the same "reuse the
    // canvas's own state as the one source of truth" principle this
    // function's own docstring already establishes for `hiddenByCanvas`.
    const query = searchInput.value.trim().toLowerCase();
    document.querySelectorAll(".graph-fallback-list li[data-node]").forEach((li) => {
      const el = cy.getElementById(li.dataset.node);
      const hiddenByCanvas = el.empty() || el.style("display") === "none";
      const label = el.empty() ? "" : String(el.data("label"));
      const hiddenBySearch = query.length > 0 && !label.toLowerCase().includes(query);
      li.hidden = hiddenByCanvas || hiddenBySearch;
    });

    // Hides a whole "Pages"/"Not created yet"/"Tags" section (its <h3>
    // AND its now-empty <ul>) once every <li> inside it is hidden --
    // found auditing this in round 33. The `graph_fallback` macro
    // (_macros.html) only decides once, at server-render time,
    // whether each section's <h3> appears at all -- based on whether
    // that category is non-empty for the WHOLE graph -- but the loop
    // just above only ever toggles individual <li>s. Without this, a
    // search query matching nothing left a "Pages" heading (or "Tags",
    // or "Not created yet") visible with an empty <ul> underneath it --
    // unlike every other list surface in this app (page list, tag view,
    // backlinks all show an explicit empty-state <li> instead), a
    // screen-reader user navigating by heading here landed on a heading
    // followed by silence, with no way to tell whether that's by design
    // or the search simply matched nothing.
    document.querySelectorAll(".graph-fallback-section").forEach((section) => {
      section.hidden = section.querySelectorAll("li[data-node]:not([hidden])").length === 0;
    });
  }

  function runLayout(fit = true) {
    // `fit` defaults to true (re-center/re-scale the viewport to the newly
    // laid-out elements) for the low-frequency, deliberate actions below
    // (initial load, depth +/-, hideOrphans/showTags toggle) where jumping
    // to a fresh view of the new node set is expected. The repel/link-
    // distance sliders pass `false` explicitly: their `input` event fires
    // continuously on every tick of a drag (not just on release), so
    // wiring them to the same fit:true default used to yank the viewport
    // back to an auto-fit on every pixel of the drag, discarding whatever
    // pan/zoom the user had set -- fighting the dedicated Fit button below,
    // which exists precisely so re-fitting is something the user asks for,
    // not something that happens as a side effect of nudging a slider
    // (found auditing this).
    const visible = cy.elements(":visible");
    if (visible.length === 0) return;
    visible
      .layout({
        name: "cose",
        animate: false,
        fit: fit,
        padding: 24,
        nodeRepulsion: Number(repelSlider.value),
        idealEdgeLength: Number(linkDistSlider.value),
        nodeOverlap: 12,
        gravity: 60,
        numIter: 1000,
      })
      .run();
  }

  searchInput.addEventListener("input", refreshVisibility);
  hideOrphansCheckbox.addEventListener("change", () => {
    refreshVisibility();
    runLayout();
  });
  showTagsCheckbox.addEventListener("change", () => {
    if (showTagsCheckbox.checked && tagEls === null) {
      tagEls = buildTagEls();
      cy.add(tagEls);
    }
    refreshVisibility();
    runLayout();
  });
  repelSlider.addEventListener("input", () => runLayout(false));
  linkDistSlider.addEventListener("input", () => runLayout(false));
  fitBtn.addEventListener("click", () => cy.fit(cy.elements(":visible"), 30));

  function setDepth(next) {
    depth = Math.max(1, Math.min(next, 6));
    depthValueEl.textContent = String(depth);
    focusSet = computeFocusSet();
    refreshVisibility();
    runLayout();
  }
  depthDownBtn.addEventListener("click", () => setDepth(depth - 1));
  depthUpBtn.addEventListener("click", () => setDepth(depth + 1));

  if (GRAPH_DATA.focus) {
    focusSet = computeFocusSet();
    if (focusSet) {
      depthControl.style.display = "inline-flex";
      depthValueEl.textContent = String(depth);
    }
  }
  refreshVisibility();
  runLayout();
})();
