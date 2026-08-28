// Opens the Office attachment dialog. Loaded only on pages that actually
// carry an `![[report.xlsx]]` embed -- view_page.html gates it on
// `needs_office`, the same way it gates the mermaid bundle on `needs_mermaid`.
//
// XSS, since this is the one file in the feature that touches the DOM
// directly:
//
//   * `panel.innerHTML` (below) is assigned the body of `/assets/.../preview`,
//     which is THIS SERVER's own Jinja-rendered fragment -- built by a macro
//     out of dataclasses, with autoescaping on and nothing in it exempted
//     from that escaping.
//     It is the identical trust argument `view_page.html` already makes when
//     it renders `content_html` unescaped, one layer out: our own escaped
//     output, not a library's HTML and not the attachment's bytes. It is also
//     the only HTML sink under `templates/js/`, and
//     `test_every_html_sink_in_the_page_scripts_is_declared` fails if a
//     second one appears -- the JS-side counterpart of the guard that walks
//     Python for unescaped-markup constructors.
//   * Everything else a reader can influence -- the file name, an error
//     message -- goes through `textContent`, which cannot create an element.
//   * No `href` is ever built from a string: `link.href` is copied from the
//     anchor the reader clicked, which the server rendered and escaped.
//   * No enhancement below adds a sink of its own. `initGrid`: the
//     readout bar is built with `createElement` and filled with
//     `textContent`, the cell references it shows are read back out of the
//     header cells this server rendered, and everything else it touches is a
//     class name or the `hidden` property. `initDoc`: it reads an `id` off an
//     anchor this server rendered, looks it up inside the panel, and calls
//     `scrollIntoView`/`focus`. `paginate`: it builds sheets with
//     `createElement`/`textContent`, MOVES nodes this server rendered with
//     `appendChild` and `Range.extractContents()`, and sets class names plus
//     one `data-cont` attribute of its own minting -- no string it handles
//     ever becomes markup. `innerHTML` stays at one.
(function () {
  var dialog = document.getElementById("office-preview");
  if (!dialog || typeof dialog.showModal !== "function") return;
  var panel = dialog.querySelector(".office-preview-body");
  var title = dialog.querySelector(".office-preview-title");
  var link = dialog.querySelector(".office-preview-download");
  var opener = null;

  function fail(message) {
    // textContent, and a message this file owns: a failed fetch must not put
    // the server's response body on the screen, and it must still leave the
    // download button -- which is a sibling of this panel and never touched.
    panel.textContent = message;
  }

  function open(anchor) {
    opener = anchor;
    title.textContent = anchor.textContent;
    link.href = anchor.href;
    panel.textContent = "Loading preview…";
    dialog.showModal();
    fetch(anchor.href + "/preview", { headers: { Accept: "text/html" } })
      .then(function (response) {
        if (!response.ok) throw new Error(String(response.status));
        return response.text();
      })
      .then(function (html) {
        // Guarded on the dialog still being open for THIS anchor: a reader
        // who closes the dialog and opens another attachment before the first
        // response lands would otherwise see the wrong file's contents under
        // the right file's name.
        if (!dialog.open || opener !== anchor) return;
        panel.innerHTML = html;
        try {
          initGrid(panel);
          initDoc(panel);
        } catch (error) {
          // The fragment is already on screen and every pane in it is
          // visible and carries its own `<h3>`, so the fallback for a bug in
          // here is the vertical stack of NAMED sheets this feature replaced
          // -- degraded, never blank, and never four grids a reader cannot
          // tell apart. That is the whole reason the panes and their headings
          // do not ship `hidden` and the tab strip does.
        }
      })
      .catch(function () {
        if (!dialog.open || opener !== anchor) return;
        fail("This preview could not be loaded. The file itself can still be downloaded.");
      });
  }

  // -- the spreadsheet grid ---------------------------------------------------
  //
  // Everything a frozen header, frozen row numbers and sheet tabs need is CSS
  // (`position: sticky`, a scrollport with a height, a real radio group). What
  // is left, and the only reason there is any script here at all, is:
  //
  //   * hiding the panes the reader is not looking at, hiding each pane's own
  //     `<h3>` name once the tab carries it, and REVEALING the tab strip. The
  //     FRAGMENT ships every pane visible and named on purpose, so a failure
  //     in here degrades to the vertical stack this feature replaced rather
  //     than to one sheet of four with no way to reach the rest -- the same
  //     rule `sidebar_tree` follows by shipping `<details open>` and letting
  //     sidebar.js re-collapse. The strip is the other way round because it
  //     is the one thing here that does nothing on its own: the radios still
  //     check and restyle on click, so an unwired strip looks live and is
  //     inert. Shipped `hidden`, revealed only once it is wired.
  //   * the readout bar, which is what makes a clipped cell honest: the grid
  //     gives every column the same width so the header can stay frozen, and
  //     a value wider than its column is cut off on screen. Selecting the cell
  //     puts its reference and its value above the grid.
  //   * the cell REFERENCE, which cannot be read off the DOM directly.
  //     `cell.cellIndex` is the index among its row's own cells and is wrong
  //     for every row under a merge -- a `rowspan` above shifts everything to
  //     its right without appearing in the row at all. `buildIndex` runs the
  //     HTML table anchoring algorithm instead, lazily, once per sheet.
  function buildIndex(table) {
    // `carry[c]` is how many further rows column `c` is still occupied by a
    // `rowspan` from above. Raised to the full span and decremented at the end
    // of each row, so a cell with `rowspan="3"` blocks the next two rows. It
    // only ever GROWS -- see the `Math.max` below.
    var carry = [];
    var rows = table.tBodies[0] ? table.tBodies[0].rows : [];
    var index = { cells: new Map(), rows: [] };
    for (var r = 0; r < rows.length; r++) {
      var entries = [];
      var column = 0;
      var cells = rows[r].cells;
      for (var i = 0; i < cells.length; i++) {
        while (carry[column] > 0) column++;
        var cell = cells[i];
        var across = cell.colSpan || 1;
        var down = cell.rowSpan || 1;
        // `Math.max`, not `=`, and for the same reason `office.py`'s
        // `_apply_merges()` takes a max: a span's `colspan` reaches over
        // columns a TALLER span from an earlier row is still occupying (its
        // own anchor column cannot be one -- the `while` above skips those --
        // but the columns to its right can), and assigning there frees that
        // column early. Measured in Chromium on `C1:C5` then `A2:D3`: this
        // line cut `carry[3]` from 4 to 2, column C came free two rows early,
        // and the readout named the cell the file calls **D4** `C4` (and
        // `E4` `D4`, and both again on row 5) -- under the fragment's own
        // note that the column letters are the sheet's own addresses. The
        // server had already got this right, so the bar was disagreeing with
        // the grid it sits above.
        if (down > 1) for (var k = 0; k < across; k++) carry[column + k] = Math.max(carry[column + k] || 0, down);
        if (cell.tagName === "TD") {
          // Minus one: the row-number `<th>` occupies grid column 0, and the
          // sheet's own column A is the one after it.
          var entry = { column: column - 1, across: across, cell: cell, row: r };
          entries.push(entry);
          index.cells.set(cell, entry);
        }
        column += across;
      }
      for (var c = 0; c < carry.length; c++) if (carry[c] > 0) carry[c]--;
      index.rows.push(entries);
    }
    return index;
  }

  function reference(entry) {
    var table = entry.cell.closest("table");
    var head = table.tHead ? table.tHead.rows[0] : null;
    // Both halves are read back out of cells THIS SERVER rendered -- the
    // column letter out of the `<thead>` (generated from a fixed alphabet)
    // and the row number out of the row's own `<th>` (the number the file
    // gave the row). Neither is recomputed here, so the bar cannot disagree
    // with the gutter the reader is looking at.
    var letter = head && head.cells[entry.column + 1] ? head.cells[entry.column + 1].textContent : "";
    var number = entry.cell.parentNode.cells[0] ? entry.cell.parentNode.cells[0].textContent : "";
    return letter + number;
  }

  function initGrid(root) {
    var workbook = root.querySelector(".office-workbook");
    if (!workbook) return;
    var panes = Array.prototype.slice.call(workbook.querySelectorAll(".office-pane"));
    var radios = Array.prototype.slice.call(workbook.querySelectorAll(".office-tab > input"));
    var current = null;
    var readout = null;
    var refSpan = null;
    var value = null;

    if (workbook.querySelector(".office-grid")) {
      readout = document.createElement("div");
      readout.className = "office-readout";
      refSpan = document.createElement("span");
      refSpan.className = "office-readout-ref";
      value = document.createElement("span");
      value.className = "office-readout-value";
      // Announced when a keyboard user arrows onto a new cell; "polite" so it
      // waits for a pause rather than interrupting.
      value.setAttribute("aria-live", "polite");
      readout.appendChild(refSpan);
      readout.appendChild(value);
      workbook.insertBefore(readout, workbook.querySelector(".office-panes"));
      clear();
    }

    function clear() {
      if (current) {
        current.cell.classList.remove("office-cur");
        current = null;
      }
      var marked = workbook.querySelectorAll(".office-cur-head");
      for (var i = 0; i < marked.length; i++) marked[i].classList.remove("office-cur-head");
      if (refSpan) refSpan.textContent = "";
      if (value) value.textContent = "Select a cell to see its value.";
    }

    function select(entry) {
      clear();
      current = entry;
      entry.cell.classList.add("office-cur");
      var table = entry.cell.closest("table");
      var head = table.tHead ? table.tHead.rows[0] : null;
      if (head && head.cells[entry.column + 1]) head.cells[entry.column + 1].classList.add("office-cur-head");
      var gutter = entry.cell.parentNode.cells[0];
      if (gutter) gutter.classList.add("office-cur-head");
      if (refSpan) refSpan.textContent = reference(entry);
      // textContent, always: this is a cell off an attacker-supplied
      // workbook, and it is the same string the grid is already showing --
      // the bar exists because the GRID clips it, not because it is a
      // different value.
      if (value) value.textContent = entry.cell.textContent;
      // `scrollIntoView`, not `focus()`: focus scrolling ignores
      // `scroll-margin` in the inline axis, which is what stops a cell from
      // being scrolled to a place the frozen gutter is covering.
      entry.cell.scrollIntoView({ block: "nearest", inline: "nearest" });
    }

    function step(entry, rowDelta, columnDelta) {
      var index = entry.cell.closest("table").officeIndex;
      if (columnDelta) {
        var line = index.rows[entry.row];
        var at = line.indexOf(entry);
        return line[at + columnDelta] || entry;
      }
      var target = index.rows[entry.row + rowDelta];
      if (!target || !target.length) return entry;
      // The cell in the next row that holds this column -- or, where a merge
      // means no cell starts there, the nearest one that does.
      var best = target[0];
      for (var i = 0; i < target.length; i++) {
        if (target[i].column <= entry.column && entry.column < target[i].column + target[i].across) return target[i];
        if (Math.abs(target[i].column - entry.column) < Math.abs(best.column - entry.column)) best = target[i];
      }
      return best;
    }

    function indexFor(table) {
      // Lazily, and once: a reader who never opens the fourth sheet never
      // pays for indexing it.
      if (!table.officeIndex) table.officeIndex = buildIndex(table);
      return table.officeIndex;
    }

    var scrolls = workbook.querySelectorAll(".office-grid-scroll");
    for (var s = 0; s < scrolls.length; s++) {
      scrolls[s].addEventListener("click", function (event) {
        var cell = event.target.closest ? event.target.closest("td") : null;
        var table = cell && cell.closest("table.office-grid");
        if (!cell || !table) return;
        var entry = indexFor(table).cells.get(cell);
        if (entry) select(entry);
      });
      scrolls[s].addEventListener("keydown", function (event) {
        var deltas = { ArrowUp: [-1, 0], ArrowDown: [1, 0], ArrowLeft: [0, -1], ArrowRight: [0, 1] };
        var delta = deltas[event.key];
        if (!delta || event.metaKey || event.ctrlKey || event.altKey) return;
        var table = this.querySelector("table.office-grid");
        if (!table) return;
        var index = indexFor(table);
        // With nothing selected the first arrow selects the first cell, so
        // the grid is reachable from the keyboard without a click first --
        // the scroll container is a tab stop precisely so it can be.
        var entry = current && index.cells.has(current.cell)
        ? step(current, delta[0], delta[1])
        : (index.rows[0] || [])[0];
        if (!entry) return;
        event.preventDefault();
        select(entry);
      });
    }

    if (panes.length > 1 && radios.length === panes.length) {
      var tabs = workbook.querySelector(".office-tabs");
      var show = function (position) {
        for (var i = 0; i < panes.length; i++) panes[i].hidden = i !== position;
        // A reference from the sheet the reader just left is exactly the
        // almost-true this feature's notes exist to refuse.
        clear();
      };
      // Only now: the strip is wired, so it can be seen. The `<h3>` names go
      // the other way -- the tab is showing the name from here on, and two
      // copies of it above one grid is noise.
      if (tabs) tabs.hidden = false;
      var headings = workbook.querySelectorAll(".office-pane > .office-sheet-name");
      for (var h = 0; h < headings.length; h++) headings[h].hidden = true;
      for (var r = 0; r < radios.length; r++) {
        radios[r].addEventListener("change", function () {
          if (this.checked) show(radios.indexOf(this));
        });
      }
      var checked = radios.filter(function (radio) {
        return radio.checked;
      })[0];
      show(checked ? radios.indexOf(checked) : 0);
    }
  }

  // -- pages ------------------------------------------------------------------
  //
  // The server sends ONE continuous sheet. This is what cuts it into pages, and
  // every rule below exists because the alternatives were built and measured:
  //
  //   * A boundary DRAWN over the continuous flow (a repeating gradient) is
  //     free and degrades perfectly, and is rejected on one measurement: 41 of
  //     82 boundaries fell through the middle of a line of text -- a rule
  //     across a heading's glyphs, which no printer produces. It also has no
  //     per-page element, so it cannot carry "Preview page 3 of 12", and an
  //     unlabelled boundary is exactly the invented fact this feature refuses.
  //   * CSS multicol fragments for free but will not fragment a table inside a
  //     scroll container, so a 100-row table runs off the bottom of its page
  //     onto the desk; and it, too, has nothing to label.
  //   * Appending block-by-block and asking the browser after each one is
  //     exact and costs one forced layout per block -- at most 400 of them,
  //     `office.py`'s `_MAX_BLOCKS`, which is applied with `del
  //     blocks[_MAX_BLOCKS:]` before `_group_lists()` can only reduce the
  //     count, and this article gets exactly one top-level child per block --
  //     for the identical page assignment this gets in three. (That number
  //     read 578 for one round, which is not a count this fragment can
  //     reach.)
  //
  // So: ONE read phase in which nothing writes to the DOM -- a single layout
  // serves all of it -- which decides both the page assignment and every cut
  // point, then ONE write phase that performs them. Viewport coordinates
  // throughout, because that is the system `Range.getClientRects()` answers in.
  //
  // No new HTML sink: `createElement`, `textContent`, `appendChild`,
  // `Range.extractContents`, class names and one `data-cont` attribute of this
  // file's own minting. `innerHTML` stays at exactly one.

  // THE BOUND IN FRONT OF THE WORK, and it is not optional. `_MAX_BLOCKS`
  // bounds BLOCKS; this function's cost is driven by PAGES and LINES, which the
  // file controls. A 5,914-byte `.docx` of three paragraphs reaches the
  // template as ~1.1M characters -- office.py's `_MAX_PARAGRAPH_TEXT` is the
  // server half of that -- and planning splits over hundreds of pages is real
  // main-thread time. One `getBoundingClientRect()` on the continuous article
  // decides it, before a line is measured or a node is moved.
  var MAX_PAGES = 300;
  var TOO_LONG = "This document is longer than " + MAX_PAGES + " pages, so it is shown as one continuous sheet instead.";

  function noteList(root) {
    return root.querySelector(".office-preview-notes");
  }

  // Says out loud that a mode was refused. Without it the reader sees the old
  // flat rendering and has no way to know pages were available and declined.
  function refuse(root, sentence) {
    var list = noteList(root);
    if (!list) return;
    var item = document.createElement("li");
    item.textContent = sentence;
    list.appendChild(item);
  }

  // The note swap, and it happens HERE rather than in the fragment because
  // "these are this preview's pages" is only true once this function has
  // actually laid them out. The fragment ships the continuous-sheet note
  // visible and the paged notes `hidden`; a dead script leaves the true one.
  function notePaged(root) {
    var list = noteList(root);
    if (!list) return;
    var flat = list.querySelectorAll(".office-note-flat");
    for (var i = 0; i < flat.length; i++) flat[i].remove();
    var paged = list.querySelectorAll(".office-note-paged");
    for (var j = 0; j < paged.length; j++) paged[j].hidden = false;
  }

  function newSheet(article, number) {
    var sheet = document.createElement("div");
    sheet.className = "office-sheet";
    var flow = document.createElement("div");
    flow.className = "office-sheet-flow";
    sheet.appendChild(flow);
    article.appendChild(sheet);
    return flow;
  }

  // The label is written only once the total is known, and it carries the
  // qualifier in the same phrase as the number: a reader who lands on page 8
  // of a long scroll never sees a note at the bottom, so "Preview page 8 of
  // 37" has to say whose pages these are by itself.
  function labelSheets(article, total) {
    var sheets = article.children;
    for (var i = 0; i < sheets.length; i++) {
      var label = document.createElement("div");
      label.className = "office-sheet-num";
      label.textContent = "Preview page " + (i + 1) + " of " + total;
      sheets[i].appendChild(label);
    }
  }

  // The paper's real content box, read off a real sheet rather than computed
  // from the custom properties: the sheet has a 1px border and `box-sizing:
  // border-box`, so height minus the two margins is 2px too generous. Absolute
  // and hidden so the probe cannot disturb the layout it is measuring.
  function paperBox(article) {
    var probe = document.createElement("div");
    probe.className = "office-sheet";
    probe.style.position = "absolute";
    probe.style.visibility = "hidden";
    probe.style.left = "-9999px";
    article.appendChild(probe);
    var style = getComputedStyle(probe);
    var box = {
      height: probe.clientHeight - parseFloat(style.paddingTop) - parseFloat(style.paddingBottom),
      width: probe.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight)
    };
    probe.remove();
    return box;
  }

  // The whitespace-only text nodes the macro leaves between blocks, removed so
  // the packer only ever walks elements.
  function stripBlankText(article) {
    var node = article.firstChild;
    while (node) {
      var next = node.nextSibling;
      if (node.nodeType === 3 && !/\S/.test(node.nodeValue)) article.removeChild(node);
      node = next;
    }
  }

  // One client rect per LINE BOX. `getClientRects()` gives one per inline box,
  // so they are merged by top edge.
  function mergedLines(node) {
    var range = document.createRange();
    range.selectNodeContents(node);
    var rects = range.getClientRects();
    var lines = [];
    for (var i = 0; i < rects.length; i++) {
      if (!rects[i].height) continue;
      var last = lines[lines.length - 1];
      if (last && Math.abs(last.top - rects[i].top) < 2) last.bottom = Math.max(last.bottom, rects[i].bottom);
      else lines.push({ top: rects[i].top, bottom: rects[i].bottom });
    }
    return lines;
  }

  function flattenText(node) {
    var walker = document.createTreeWalker(node, NodeFilter.SHOW_TEXT);
    var parts = [];
    var total = 0;
    var text;
    while ((text = walker.nextNode())) {
      parts.push({ node: text, start: total, len: text.nodeValue.length });
      total += text.nodeValue.length;
    }
    return { parts: parts, total: total };
  }

  function locate(flat, offset) {
    var lo = 0;
    var hi = flat.parts.length - 1;
    while (lo < hi) {
      var mid = (lo + hi) >> 1;
      if (flat.parts[mid].start + flat.parts[mid].len < offset) lo = mid + 1;
      else hi = mid;
    }
    var part = flat.parts[lo];
    return { node: part.node, offset: Math.max(0, Math.min(part.len, offset - part.start)) };
  }

  // The character offset at which the line ending below `limit` begins,
  // searched FORWARD FROM THE PREVIOUS CUT. Three things here are each a bug
  // that was measured rather than a preference:
  //
  //   * `caretRangeFromPoint` looks like the O(1) answer and only answers for
  //     points inside the VISIBLE viewport -- 64 of 69 straddling blocks came
  //     back null and were silently pushed whole instead of split.
  //   * Anchoring at `from` and not at 0 is the difference between linear and
  //     quadratic: a Range's rect costs about what it covers, so probing from
  //     the top of the block for every cut made one long paragraph's splits
  //     cost 12.3 seconds.
  //   * `lo` is the smallest end-offset that REACHES the line, so the line's
  //     first character is `lo - 1`. Cutting at `lo` leaves one character
  //     behind, and under `white-space: pre-wrap` that is a whole extra line.
  function offsetAtLine(flat, limit, from) {
    if (!flat.parts.length) return null;
    var range = document.createRange();
    var start = locate(flat, from);
    function reaches(offset) {
      var point = locate(flat, offset);
      range.setStart(start.node, start.offset);
      try {
        range.setEnd(point.node, point.offset);
      } catch (error) {
        return true;
      }
      return range.getBoundingClientRect().bottom > limit + 0.5;
    }
    var step = 256;
    var hi = Math.min(flat.total, from + step);
    while (hi < flat.total && !reaches(hi)) {
      step *= 2;
      hi = Math.min(flat.total, from + step);
    }
    var lo = from;
    while (lo < hi) {
      var mid = (lo + hi) >> 1;
      if (reaches(mid)) hi = mid;
      else lo = mid + 1;
    }
    var at = Math.max(from, lo - 1);
    var where = locate(flat, at);
    where.global = at;
    return where;
  }

  // Where a block may be cut, as BOX edges in viewport space -- `edges[u]` is
  // where unit `u` starts and `edges[n]` is the block's own bottom. Box edges
  // and not text rects: a text rect omits the half-leading at both ends of a
  // paragraph, and going through them put 54 of 83 pages over their paper by
  // up to 59px.
  function unitsOf(node, boxTop, boxHeight) {
    var edges = [boxTop];
    var u;
    if (node.tagName === "P" || node.tagName === "BLOCKQUOTE") {
      var lines = mergedLines(node);
      if (lines.length < 2) return null;
      var padTop = lines[0].top - boxTop;
      for (u = 1; u < lines.length; u++) edges.push(lines[u].top - padTop);
      edges.push(boxTop + boxHeight);
      return { kind: "text", n: lines.length, edges: edges, lines: lines };
    }
    var kids = null;
    var kind = null;
    if (node.tagName === "UL") {
      kids = node.children;
      kind = "items";
    } else if (node.classList && node.classList.contains("office-scroll")) {
      var table = node.querySelector("table");
      var body = table && (table.tBodies[0] || table);
      if (!body) return null;
      kids = body.rows;
      kind = "rows";
    }
    if (!kids || kids.length < 2) return null;
    for (u = 1; u < kids.length; u++) edges.push(kids[u].getBoundingClientRect().top);
    edges.push(boxTop + boxHeight);
    return { kind: kind, n: kids.length, edges: edges };
  }

  // The cuts are performed from the LAST one backwards, so every recorded
  // (container, offset) is still valid when it is used. A tail is a shallow
  // clone with `data-cont` set, which is this file's own attribute and nothing
  // the file chose, and with the `id` stripped -- which today strips nothing.
  // That is worth stating rather than leaving as an implied guarantee: this
  // function is only ever handed a `kind: "text"` unit, `unitsOf` returns that
  // kind only for `<p>`/`<blockquote>`, and the ONE element the document
  // fragment gives an `id` is a heading (`h3`..`h6`, `id="office-hN"`), which
  // `unitsOf` answers `null` for and which is therefore moved whole, never
  // cut. So the duplicate-id ambiguity the outline lookup would suffer from
  // (`root.querySelector("[id='...']")` matching a tail) is not reachable
  // through here; the call stays as the shape a future cuttable, id-bearing
  // element would need, and `cutItems`/`cutRows` would need it too -- they
  // strip nothing. Note that `extractContents()` across
  // a partially-selected `<strong>` clones that ancestor into the tail, so the
  // paginated DOM is no longer a pure function of the server's fragment.
  function cutText(node, cuts) {
    var tails = [];
    for (var i = cuts.length - 1; i >= 0; i--) {
      var range = document.createRange();
      range.setStart(cuts[i].container, cuts[i].offset);
      range.setEndAfter(node.lastChild);
      var tail = node.cloneNode(false);
      tail.removeAttribute("id");
      tail.setAttribute("data-cont", "1");
      tail.appendChild(range.extractContents());
      tails.unshift(tail);
    }
    return tails;
  }

  function cutRows(scroll, cuts) {
    var table = scroll.querySelector("table");
    var body = table.tBodies[0] || table;
    var tails = [];
    for (var i = cuts.length - 1; i >= 0; i--) {
      var wrap = scroll.cloneNode(false);
      wrap.setAttribute("data-cont", "1");
      var copy = table.cloneNode(false);
      var section = document.createElement("tbody");
      while (body.rows.length > cuts[i].at) section.appendChild(body.rows[cuts[i].at]);
      copy.appendChild(section);
      wrap.appendChild(copy);
      tails.unshift(wrap);
    }
    return tails;
  }

  function cutItems(list, cuts) {
    var tails = [];
    for (var i = cuts.length - 1; i >= 0; i--) {
      var tail = list.cloneNode(false);
      tail.setAttribute("data-cont", "1");
      while (list.children.length > cuts[i].at) tail.appendChild(list.children[cuts[i].at]);
      tails.unshift(tail);
    }
    return tails;
  }

  function paginate(root) {
    var doc = root.querySelector(".office-doc");
    if (!doc || doc.classList.contains("office-paged")) return;
    var article = doc.querySelector(".office-page");
    if (!article || !article.children.length) return;
    stripBlankText(article);

    var paper = paperBox(article);
    if (!(paper.height > 0) || !(paper.width > 0)) return;
    // MEASURE WHERE YOU LAY OUT. The continuous sheet and the paged sheet take
    // the same geometry classes, so their content widths are equal unless the
    // viewport has squeezed the flat one (`--page-squeeze`, the phone rule).
    // Paginating anyway would pack blocks measured at one width onto paper of
    // another -- four of seven pages over their own paper by up to 133px, and
    // a "page" that holds 154px of text is not a page.
    var flat = getComputedStyle(article);
    var flatWidth = article.clientWidth - parseFloat(flat.paddingLeft) - parseFloat(flat.paddingRight);
    if (Math.abs(flatWidth - paper.width) > 1) {
      // The SIZE half of this state is said by the fragment itself
      // (`.office-note-squeezed`, swapped in by the same query that does the
      // squeezing), because a reader whose script never ran is in it too.
      // What is left for this sentence is the half only this function knows.
      //
      // IT NAMES REOPENING, NOT WIDENING, because reopening is the recovery
      // this file actually implements. Pagination is reached once per fragment
      // load (`initDoc` -> `schedulePagination`) and there is no `resize`
      // listener; the one MediaQueryList here is the outline's. So the earlier
      // wording -- "a wider window shows them" -- promised a live recovery
      // that does not happen: measured, a refusal at 600px was still there,
      // with zero sheets, after widening to 1500px, sitting under the
      // media-query note that had by then swapped back to "The page size is
      // the file's own". Closing the dialog clears the panel and the next open
      // refetches the fragment, so the sentence below is a true instruction.
      // Making the crossing retry instead is the other fix, and it is a real
      // one: it needs a module-scope listener (the shape `syncOutline` uses),
      // and it has to take this note back off before it re-runs.
      refuse(root, "Pages are not laid out at this window width; reopen the preview in a wider window to see them.");
      return;
    }
    var H = paper.height;
    var estimate = Math.ceil(article.getBoundingClientRect().height / H);
    if (estimate > MAX_PAGES) {
      refuse(root, TOO_LONG);
      return;
    }

    var kids = [];
    var i;
    for (i = 0; i < article.children.length; i++) kids.push(article.children[i]);

    // ---- read phase. Nothing below writes to the DOM. ----------------------
    var tops = [];
    var own = [];
    for (i = 0; i < kids.length; i++) {
      var box = kids[i].getBoundingClientRect();
      tops.push(box.top);
      own.push(box.height);
    }
    // The collapsed margin between block i and block i+1, taken from the
    // layout rather than from `getComputedStyle`, which reports the two
    // margins that collapsed and not the one that resulted.
    var gap = [];
    for (i = 0; i + 1 < kids.length; i++) gap.push(tops[i + 1] - tops[i] - own[i]);
    gap.push(0);

    var plan = [];
    var cur = 0;
    var page = 0;

    // A heading alone at the foot of a page follows its section over. It has to
    // be CHARGED to the page it moves onto: not charging put four of 85 pages
    // over their own paper, and the tall sweep at the end is what caught it.
    function pushHeading(from, to) {
      if (!plan.length) return 0;
      var last = plan[plan.length - 1];
      if (last.page !== from || last.cuts || !last.node.classList) return 0;
      if (!last.node.classList.contains("office-h")) return 0;
      last.page = to;
      return own[last.idx] + gap[last.idx];
    }

    for (i = 0; i < kids.length; i++) {
      // THE CEILING, ON THE PAGES ACTUALLY PACKED. `estimate` above is the
      // bound in front of the WORK and it is a lower bound on the pages: it
      // assumes perfect packing, while every block that cannot be cut wastes
      // the rest of its page. Measured, 400 tables each just over half a page
      // tall estimated 212 and packed 400, labelled "Preview page 400 of 400"
      // for a document this ceiling exists to refuse past 300. So the same
      // number is applied a second time, here, where the pages are real --
      // and still before anything is written, so the refusal is a clean
      // fallback to the continuous sheet rather than a partial layout.
      if (page + 1 > MAX_PAGES) break;
      var node = kids[i];
      if (cur + own[i] <= H + 0.5) {
        plan.push({ node: node, page: page, idx: i });
        cur += own[i] + gap[i];
        continue;
      }
      var carried = 0;
      var info = unitsOf(node, tops[i], own[i]);
      var placed = false;
      if (info) {
        var edges = info.edges;
        var bottom = tops[i] - cur + H;
        var cuts = [];
        var ok = true;
        var startPage = page;
        var u;
        if (edges[1] > bottom + 0.5) {
          // Not even this block's first unit fits in what is left: it starts
          // on the next page, and a heading above it comes too.
          startPage = page + 1;
          carried = pushHeading(page, startPage);
          bottom = tops[i] + H - carried;
        }
        for (u = 1; u < info.n; u++) {
          if (edges[u + 1] <= bottom + 0.5) continue;
          // A UNIT TALLER THAN A WHOLE PAGE needs no case here, and the guard
          // that used to sit on this line could not have been it: it read
          // `if (u === startAt) continue;` over a `startAt` that began at 0
          // and was only ever assigned the current `u` AFTER this test, after
          // which `u` increments -- so `startAt < u` held at every test and
          // the branch was unreachable (proved by that invariant, and by
          // brute force over 300,000 random edge/bottom configurations,
          // monotonic and not). Both it and the variable it read are gone,
          // because a comment claiming this case is handled here is how the
          // next reader loses the cut that really handles it. What keeps such a
          // unit whole is the ORDINARY cut: this iteration cuts before it,
          // `bottom` becomes `edges[u] + H`, and because the unit alone
          // exceeds `H` the next iteration cuts after it -- one unit, one
          // page -- and the tall sweep below grows that sheet to fit it.
          var cut = { at: u };
          if (info.kind === "text") {
            info.flat = info.flat || flattenText(node);
            var caret = offsetAtLine(info.flat, info.lines[u].top, info.lastOffset || 0);
            if (!caret) {
              ok = false;
              break;
            }
            cut.container = caret.node;
            cut.offset = caret.offset;
            info.lastOffset = caret.global;
          }
          cuts.push(cut);
          bottom = edges[u] + H;
        }
        // ORPHAN CONTROL for a split block, the same rule as for a heading and
        // for the same reason: a cut at unit 1 leaves exactly one line, one
        // table row or one bullet alone at the foot of a page, which reads as
        // a rendering fault rather than as a page. Refused only when the block
        // FITS on a page by itself -- pushing a block taller than a page whole
        // does not help it, and the split is the only thing that can.
        if (ok && cuts.length && cuts[0].at === 1 && own[i] <= H) ok = false;
        if (ok && cuts.length) {
          plan.push({ node: node, page: startPage, idx: i, cuts: cuts, kind: info.kind });
          page = startPage + cuts.length;
          cur = tops[i] + own[i] - edges[cuts[cuts.length - 1].at] + gap[i];
          placed = true;
        }
      }
      if (placed) continue;
      // Cannot be cut: the whole block moves to the next page. If the split
      // branch already pushed a heading, that push stands and its height is
      // already in `carried` -- calling again would look at a plan entry that
      // is no longer on `page` and charge nothing.
      if (!carried) carried = pushHeading(page, page + 1);
      page++;
      cur = carried + own[i] + gap[i];
      plan.push({ node: node, page: page, idx: i });
      // A block taller than the paper stays WHOLE and its sheet grows
      // (`.office-sheet-tall`), so the pages it would otherwise have spanned
      // are pages no sheet is ever given anything to hold. Running the counter
      // across them minted one blank sheet per page of overflow AND counted
      // it: measured, a three-block document whose middle block is one long
      // `<li>` gave 11 sheets, 9 of them empty, with blank paper captioned
      // "Preview page 4 of 11". The grown sheet already holds the block; the
      // only thing true afterwards is that this page is full.
      if (cur > H) cur = H;
    }
    if (page + 1 > MAX_PAGES) {
      refuse(root, TOO_LONG);
      return;
    }

    // ---- write phase -------------------------------------------------------
    //
    // ATOMIC, and that is a correction rather than a nicety. `office-paged`
    // used to go on at the top of this phase while the notes were swapped at
    // the bottom, so a throw anywhere between the two left DRAWN, UNLABELLED
    // page boundaries under the note that says pages are not shown --
    // reproduced by making one `appendChild` throw: 9 sheets, 0 labels, and
    // "Pages are not shown here: this is one continuous sheet." still on
    // screen. That is the worst of both states and exactly what
    // `schedulePagination`'s comment promised could not happen. So: nothing
    // here is visible as a page until all of it has worked, and `undo()` puts
    // the document back before the throw leaves this function.
    var flows = [];
    function flowFor(number) {
      while (flows.length <= number) flows.push(newSheet(article, flows.length + 1));
      return flows[number];
    }
    // Every block, in document order, back on the continuous sheet. A block
    // that was already cut goes back as its head followed by its tails -- the
    // text is all there and in order, and it reads as two paragraphs rather
    // than one, which is a visible cost with no false fact in it. Re-merging
    // them would need `extractContents()` run backwards through a clone that
    // may have taken an ancestor with it.
    function undo() {
      doc.classList.remove("office-paged");
      for (var u = 0; u < plan.length; u++) {
        article.appendChild(plan[u].node);
        var back = plan[u].tails;
        if (back) for (var v = 0; v < back.length; v++) article.appendChild(back[v]);
      }
      for (var s = 0; s < flows.length; s++) {
        var sheet = flows[s].parentNode;
        if (sheet && sheet.parentNode) sheet.parentNode.removeChild(sheet);
      }
    }
    try {
      for (i = 0; i < plan.length; i++) {
        var entry = plan[i];
        var target = flowFor(entry.page);
        if (!entry.cuts) {
          target.appendChild(entry.node);
          continue;
        }
        var tails =
          entry.kind === "text"
            ? cutText(entry.node, entry.cuts)
            : entry.kind === "rows"
              ? cutRows(entry.node, entry.cuts)
              : cutItems(entry.node, entry.cuts);
        entry.tails = tails;
        target.appendChild(entry.node);
        for (var t = 0; t < tails.length; t++) flowFor(entry.page + 1 + t).appendChild(tails[t]);
      }
      // A sheet nothing was put on. It can only be an artefact of the
      // arithmetic above -- a heading pushed off a page whose only content it
      // was, an off-by-one -- and a blank sheet inside "Preview page N of M"
      // is a page that exists in no rendering of this file. Dropped here as
      // well as prevented above, because the number on screen has to be the
      // number of sheets a reader can actually see.
      var kept = [];
      for (i = 0; i < flows.length; i++) {
        if (flows[i].children.length) {
          kept.push(flows[i]);
          continue;
        }
        var blank = flows[i].parentNode;
        if (blank && blank.parentNode) blank.parentNode.removeChild(blank);
      }
      flows = kept;
      if (!flows.length) throw new Error("nothing was laid out");
      doc.classList.add("office-paged");
      // One pass over the finished sheets. TWO things put one over its paper,
      // and for a round this comment named only the first.
      //
      // (1) A unit that could not be cut -- a table row, a bullet or a line
      // taller than the page itself. Its sheet grows rather than spilling text
      // onto the desk.
      //
      // (2) A HEADING AND THE BLOCK UNDER IT, never rechecked as a pair. When
      // the block's first unit does not fit in what is left, `pushHeading`
      // moves the heading onto the next page and charges `carried`; if the
      // split is then refused -- by the orphan rule, or because the block has
      // one unit and there was nothing to cut -- the block goes whole onto
      // that same page as `cur = carried + own[i]`, and nothing tests that sum
      // against `H`. Every block on such a sheet would have fitted alone,
      // which is exactly the case (1) says cannot arise. Measured over 260
      // generated documents (795 finished sheets, Chromium at 1600x1000): 228
      // sheets over their paper, 3 of them this shape. The worst is 44px over
      // a 1,056px Letter sheet whose measure is 864px, carrying a 19px heading
      // and an 849px two-row table. The overflow is small, this sweep grows
      // the sheet and no text spills -- so what was wrong is the stated
      // REASON, and with it a reader's ability to tell an uncuttable unit from
      // an arithmetic slip.
      //
      // This sweep is also the backstop that turns every off-by-one in the
      // arithmetic above into a visibly tall sheet instead of text over the
      // edge, which is how three of them were found.
      for (i = 0; i < flows.length; i++) {
        if (flows[i].offsetHeight > H + 1) flows[i].parentNode.classList.add("office-sheet-tall");
      }
      labelSheets(article, flows.length);
      notePaged(root);
    } catch (error) {
      undo();
      throw error;
    }
  }

  // `document.fonts.ready` costs a microtask today -- `wiki.css` declares no
  // `@font-face`, so fonts are already loaded when the fragment lands -- and it
  // is the guard that stops this becoming a bug the first time someone adds a
  // webfont and every page boundary moves after it swaps in. The callback has
  // its own try/catch because the one in `open()` cannot reach across a
  // promise: a throw in here must leave the continuous sheet, not a half-cut
  // document.
  //
  // THIS CATCH IS NOT WHAT MAKES THAT TRUE, and for one round it was written
  // as though it were. It performs no rollback and cannot: by the time a
  // throw arrives here the DOM has already been rewritten. What makes the
  // sentence true is `paginate()`'s own write-phase catch, which puts every
  // block back, deletes its sheets and drops `office-paged` before re-raising
  // -- so what reaches this handler is always a document that has been
  // restored, and all that is left to do is stay quiet about it.
  function schedulePagination(root) {
    function run() {
      try {
        paginate(root);
      } catch (error) {
        /* `paginate()` restored the continuous sheet; its outline and notes were never changed */
      }
    }
    if (document.fonts && document.fonts.ready && typeof document.fonts.ready.then === "function") {
      document.fonts.ready.then(run, run);
    } else {
      run();
    }
  }

  // -- the document outline --------------------------------------------------
  //
  // The pane itself is entirely server-rendered and entirely CSS: real
  // `<nav><details open><ol><li><a href="#office-hN">`, sticky beside the page
  // on a wide viewport, stacked above it on a narrow one. Two things are left,
  // and neither is decoration:
  //
  //   * CLICKING A ROW. Native fragment navigation ALMOST works -- measured
  //     with this function disabled, it does scroll the dialog body and the
  //     dialog does stay open -- but it costs one history entry per click, so
  //     Back un-scrolls a dialog instead of closing it. And `getElementById`
  //     is DOCUMENT-wide: a host page that happens to carry `id="office-h2"`
  //     wins over the heading inside the dialog, and the row scrolls nothing
  //     at all. `preventDefault()` plus a lookup scoped to the panel fixes
  //     both. The worst case it is fixing is a dead link, never an element the
  //     file chose -- the id is an integer this server counted.
  //   * COLLAPSING the pane under 62rem, and RE-OPENING it above. It ships
  //     `open`, the same rule `sidebar_tree` follows, so a failure in here
  //     leaves a reader an expanded table of contents rather than a widget
  //     nobody can open. The re-opening half is not symmetry for its own
  //     sake: the collapse used to be a one-shot write at fragment-load time,
  //     so a reader who opened the preview narrow and then widened the window
  //     was left with 240px of outline column holding a 63px collapsed box
  //     (measured) -- the "column of dead space beside the page" the CSS
  //     comment argues against, arrived at from the other direction.
  //
  // No sink of its own: this reads `getAttribute`/`textContent` and sets
  // `tabindex`, a class and `scrollIntoView`. `innerHTML` stays at one.
  function initDoc(root) {
    var outline = root.querySelector(".office-outline");
    // Pagination is not gated on the outline: a document with fewer than two
    // headings has no outline pane and still has pages.
    schedulePagination(root);
    if (!outline) return;
    outline.addEventListener("click", function (event) {
      var anchor = event.target.closest ? event.target.closest("a[href^='#']") : null;
      if (!anchor || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return;
      // Scoped to the panel, and by attribute rather than by
      // `getElementById`, which would answer with the host page's element.
      var id = anchor.getAttribute("href").slice(1);
      var target = id && root.querySelector("[id='" + (window.CSS && CSS.escape ? CSS.escape(id) : id) + "']");
      if (!target) return;
      event.preventDefault();
      target.scrollIntoView({ block: "start" });
      // Focus follows the jump, so a keyboard reader continues from the
      // heading rather than from the outline row. `tabindex="-1"` makes a
      // heading focusable without putting it in the tab order.
      target.setAttribute("tabindex", "-1");
      target.focus({ preventScroll: true });
    });
    syncOutline();
  }

  // ONE MediaQueryList and ONE listener, at module scope, that look the box up
  // when they fire. A listener registered inside `initDoc` would be registered
  // again for every attachment the reader opens, and each one would keep a
  // discarded fragment's `<details>` reachable from `window`'s own
  // MediaQueryList -- the panel's other listeners are all on elements inside
  // `panel` and go when `innerHTML` replaces them.
  //
  // It fires on the CROSSING, not on every resize, so it is the layout mode
  // changing that reopens the pane, not a reader's own toggle being overruled
  // while they stay on one side of the query.
  var narrow = window.matchMedia ? window.matchMedia("(max-width: 61.99rem)") : null;
  function syncOutline() {
    var box = panel.querySelector(".office-outline-box");
    if (box && narrow) box.open = !narrow.matches;
  }
  if (narrow && narrow.addEventListener) narrow.addEventListener("change", syncOutline);

  // Delegated, so an embed inside a transcluded note or a table cell is
  // covered without the renderer having to know where it ended up.
  document.addEventListener("click", function (event) {
    var anchor = event.target.closest ? event.target.closest("a.wiki-embed-office") : null;
    if (!anchor) return;
    // A modified click is the reader asking the browser for the file, not for
    // a preview -- middle-click, ctrl/cmd-click, shift-click all keep meaning
    // what they mean everywhere else, and what they get is the download.
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    open(anchor);
  });

  dialog.addEventListener("close", function () {
    // Cleared on close so the next open cannot flash the previous file's
    // contents, and so a large preview is not retained in the DOM.
    panel.textContent = "";
    if (opener && typeof opener.focus === "function") opener.focus();
    opener = null;
  });

  // Clicking the backdrop closes it. `<dialog>` gives ESC for free; this is
  // the other half readers expect, and it checks the target is the dialog
  // itself so a click inside the panel does not close it.
  dialog.addEventListener("click", function (event) {
    if (event.target === dialog) dialog.close();
  });
})();
