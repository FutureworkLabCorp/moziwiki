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
//   * Neither enhancement below adds a sink of its own. `initGrid`: the
//     readout bar is built with `createElement` and filled with
//     `textContent`, the cell references it shows are read back out of the
//     header cells this server rendered, and everything else it touches is a
//     class name or the `hidden` property. `initDoc`: it reads an `id` off an
//     anchor this server rendered, looks it up inside the panel, and calls
//     `scrollIntoView`/`focus`. `innerHTML` stays at one.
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
    // `rowspan` from above. Set to the full span and decremented at the end of
    // each row, so a cell with `rowspan="3"` blocks the next two rows.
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
        if (down > 1) for (var k = 0; k < across; k++) carry[column + k] = down;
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
