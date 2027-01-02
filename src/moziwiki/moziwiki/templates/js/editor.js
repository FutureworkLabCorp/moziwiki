// The markdown editing surface: a formatting toolbar, keyboard shortcuts,
// list continuation, `[[` target completion, and a live preview pane.
//
// The textarea stays the source of truth, deliberately. Every enhancement
// below reads and writes `editor.value` and nothing replaces the control --
// which is what keeps two things that are already argued for somewhere else
// true without re-arguing them: the deliberate leading newline in
// edit_page.html (round 44 -- the browser eats a textarea's first LINE FEED,
// so a page whose content starts blank lost a line just by being opened),
// and edit_save.js's RFC 7232 conditional write, which reads `.value` at
// save time. An editor widget would have broken both, and the source of a
// vault whose canonical form is a `.md` file on disk is exactly what an
// author should be editing.
//
// XSS: this file has ONE HTML sink and it is the preview pane.
//
//   * `preview.innerHTML` is assigned the `html` field of `POST /preview`,
//     which is THIS SERVER's own markdown render -- mistune built with
//     `escape=True` (render.py's `build_markdown`), so raw HTML typed into
//     the editor comes back as escaped text, never as markup. It is the
//     identical trust argument `view_page.html` makes when it renders
//     `content_html` unescaped, and it is the same bytes: the route renders
//     through the same `render_page_html()` call with the same inputs. If it
//     were not safe here it would not be safe there, and the page view is
//     the one that faces anonymous readers.
//   * Everything else this file puts on screen goes through `textContent`
//     or `createElement`: the completion list's rows (page paths, which are
//     near-unrestricted -- see `_normalize_rel_path`), the preview status
//     line, and the server's own error detail on a 422. None can create an
//     element.
//   * No `href` is built here at all. The links in the preview are the
//     server's own escaped output; the toolbar writes markdown TEXT into a
//     textarea, which is not a DOM sink.
//   * The caret mirror used to place the completion list copies the
//     textarea's text with `textContent` and reads geometry back off it. It
//     is `aria-hidden` and never contains markup.
(function () {
  var editor = document.getElementById("wiki-editor");
  var preview = document.getElementById("page-content");
  if (!editor) return;

  // -- text primitives ------------------------------------------------------

  // `execCommand("insertText")` rather than assigning `.value` or calling
  // `setRangeText`, wherever the browser still has it. It is the only
  // mutation that joins the textarea's NATIVE UNDO STACK, and an editor
  // where Ctrl+Z cannot take back what a toolbar button did is worse than
  // one with no toolbar. It is formally deprecated and every engine still
  // implements it for exactly this case; the fallback below is what runs if
  // that ever stops being true, and it is correct apart from losing undo.
  function replaceRange(start, end, text, selectStart, selectEnd) {
    editor.focus();
    editor.setSelectionRange(start, end);
    var inserted = false;
    try {
      inserted = document.execCommand("insertText", false, text);
    } catch (e) {
      inserted = false;
    }
    if (!inserted) {
      var value = editor.value;
      editor.value = value.slice(0, start) + text + value.slice(end);
    }
    editor.setSelectionRange(
      selectStart === undefined ? start + text.length : selectStart,
      selectEnd === undefined ? (selectStart === undefined ? start + text.length : selectStart) : selectEnd
    );
    // `input` is not fired by a `.value` assignment, and the preview
    // listens for it. Dispatched unconditionally rather than only on the
    // fallback path so there is one code path to reason about; a duplicate
    // event costs one debounce reset, which is invisible.
    editor.dispatchEvent(new Event("input", { bubbles: true }));
  }

  // How many `ch` in a row sit at `index` walking in `step`. Used to tell
  // `*` inside `**` from a `*` of its own.
  function runLength(value, index, step, ch) {
    var n = 0;
    while (index >= 0 && index < value.length && value[index] === ch) {
      n++;
      index += step;
    }
    return n;
  }

  function lineBounds(value, start, end) {
    var from = value.lastIndexOf("\n", start - 1) + 1;
    var to = value.indexOf("\n", end);
    return { from: from, to: to === -1 ? value.length : to };
  }

  // -- toolbar --------------------------------------------------------------

  // Toggling, not just inserting: pressing Bold on already-bold text takes
  // the markers off. Without that, the button is a one-way trip and the
  // second press produces `****text****`, which is not bold at all.
  function wrapSelection(marker, placeholder) {
    var start = editor.selectionStart;
    var end = editor.selectionEnd;
    var value = editor.value;
    var selected = value.slice(start, end);
    var width = marker.length;

    if (selected.length >= width * 2 && selected.slice(0, width) === marker && selected.slice(-width) === marker) {
      var inner = selected.slice(width, selected.length - width);
      replaceRange(start, end, inner, start, start + inner.length);
      return;
    }
    // The markers may sit just OUTSIDE the selection -- what a double-click
    // on the word inside `**bold**` gives you. Unwrap that too, or the
    // button silently does the opposite of what it says on the commonest
    // way of selecting a word.
    //
    // Guarded on the RUN length, not just on the marker: without that, Italic
    // on the word inside `**bold**` sees a `*` on each side, strips one, and
    // turns bold into italic -- the author asked to add emphasis and lost the
    // emphasis that was there. Only unwrap when the run of marker characters
    // is exactly this marker and no longer.
    if (
      start >= width &&
      end + width <= value.length &&
      value.slice(start - width, start) === marker &&
      value.slice(end, end + width) === marker &&
      runLength(value, start - 1, -1, marker[0]) === width &&
      runLength(value, end, 1, marker[0]) === width
    ) {
      replaceRange(start - width, end + width, selected, start - width, start - width + selected.length);
      return;
    }
    var body = selected || placeholder || "";
    replaceRange(start, end, marker + body + marker, start + width, start + width + body.length);
  }

  // Line prefixes (`> `, `- `, `## `) toggle over every line the selection
  // touches, including the partial first and last ones -- a selection that
  // starts mid-sentence still means "these lines".
  function togglePrefix(prefix, pattern) {
    var value = editor.value;
    var bounds = lineBounds(value, editor.selectionStart, editor.selectionEnd);
    var lines = value.slice(bounds.from, bounds.to).split("\n");
    var test = pattern || new RegExp("^" + prefix.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
    var allPrefixed = lines.every(function (line) {
      return line === "" || test.test(line);
    });
    var next = lines
      .map(function (line) {
        if (line === "") return line;
        return allPrefixed ? line.replace(test, "") : prefix + line;
      })
      .join("\n");
    replaceRange(bounds.from, bounds.to, next, bounds.from, bounds.from + next.length);
  }

  // `#` cycles rather than stacking: H2 -> H3 -> plain -> H2. A button that
  // only ever adds one more `#` reaches `###### ` and then does nothing, with
  // no way back that isn't manual.
  function cycleHeading() {
    var value = editor.value;
    var bounds = lineBounds(value, editor.selectionStart, editor.selectionStart);
    var line = value.slice(bounds.from, bounds.to);
    var match = /^(#{1,6})\s+/.exec(line);
    var caret = editor.selectionStart;
    var next;
    if (!match) {
      next = "## " + line;
    } else if (match[1].length >= 6) {
      next = line.slice(match[0].length);
    } else {
      next = "#".repeat(match[1].length + 1) + " " + line.slice(match[0].length);
    }
    // Clamped to the line, not just shifted: dropping `###### ` off a
    // six-level heading is a shift of -7, and a caret that was three
    // characters into the line would otherwise land four characters into
    // the PREVIOUS one.
    var moved = Math.min(Math.max(caret + next.length - line.length, bounds.from), bounds.from + next.length);
    replaceRange(bounds.from, bounds.to, next, moved, moved);
  }

  function insertBlock(text, caretOffset) {
    var start = editor.selectionStart;
    var value = editor.value;
    // Blocks need to start their own line, or a table pasted after a
    // half-typed sentence is parsed as part of that paragraph.
    var lead = start === 0 || value[start - 1] === "\n" ? "" : "\n";
    var body = lead + text;
    replaceRange(start, editor.selectionEnd, body, start + lead.length + caretOffset, start + lead.length + caretOffset);
  }

  var ACTIONS = {
    bold: function () {
      wrapSelection("**", "bold text");
    },
    italic: function () {
      wrapSelection("*", "italic text");
    },
    strike: function () {
      wrapSelection("~~", "struck through");
    },
    code: function () {
      wrapSelection("`", "code");
    },
    heading: cycleHeading,
    quote: function () {
      togglePrefix("> ", /^>\s?/);
    },
    ul: function () {
      togglePrefix("- ", /^[-*+]\s+/);
    },
    ol: function () {
      togglePrefix("1. ", /^\d+\.\s+/);
    },
    task: function () {
      togglePrefix("- [ ] ", /^[-*+]\s+\[[ xX]\]\s+/);
    },
    link: function () {
      var start = editor.selectionStart;
      var end = editor.selectionEnd;
      var selected = editor.value.slice(start, end) || "text";
      var text = "[" + selected + "](url)";
      // Caret lands on `url`, selected, because that is the part the author
      // still has to supply -- the label they already typed.
      replaceRange(start, end, text, start + selected.length + 3, start + selected.length + 6);
    },
    wikilink: function () {
      var start = editor.selectionStart;
      var end = editor.selectionEnd;
      var selected = editor.value.slice(start, end);
      replaceRange(start, end, "[[" + selected + "]]", start + 2 + selected.length, start + 2 + selected.length);
      // Opening the completion list straight away is the point of the
      // button: it exists to answer "what pages are there?".
      openCompletion();
    },
    fence: function () {
      insertBlock("```\n\n```\n", 4);
    },
    table: function () {
      insertBlock("| Column | Column |\n| --- | --- |\n|  |  |\n", 2);
    },
    callout: function () {
      insertBlock("> [!note] Title\n> Body\n", 9);
    },
  };

  var toolbar = document.querySelector(".editor-toolbar");
  if (toolbar) {
    toolbar.addEventListener("click", function (event) {
      var button = event.target.closest("button[data-md]");
      if (!button) return;
      event.preventDefault();
      var action = ACTIONS[button.getAttribute("data-md")];
      if (action) action();
    });
  }

  // -- keyboard -------------------------------------------------------------

  // Escape releases the Tab trap for one keystroke. Trapping Tab is what
  // makes indentation work and is also what strands a keyboard-only user in
  // the textarea with no way to reach Save; this is the standard escape
  // hatch (WAI-ARIA's own advice for multi-line text controls that take Tab).
  var tabEscapes = false;

  editor.addEventListener("keydown", function (event) {
    if (completionOpen() && handleCompletionKey(event)) return;

    var meta = event.metaKey || event.ctrlKey;
    if (meta && !event.altKey) {
      var key = event.key.toLowerCase();
      if (key === "b") {
        event.preventDefault();
        ACTIONS.bold();
        return;
      }
      if (key === "i") {
        event.preventDefault();
        ACTIONS.italic();
        return;
      }
      if (key === "k") {
        event.preventDefault();
        ACTIONS.link();
        return;
      }
      if (key === "s") {
        // The browser's own "save this page as a file" is never what someone
        // pressing Ctrl+S in a text editor means.
        event.preventDefault();
        if (typeof saveWikiPage === "function") saveWikiPage();
        return;
      }
    }

    if (event.key === "Escape") {
      tabEscapes = true;
      return;
    }

    if (event.key === "Tab" && !meta) {
      if (tabEscapes) {
        tabEscapes = false;
        return; // let focus move
      }
      event.preventDefault();
      indent(event.shiftKey);
      return;
    }
    tabEscapes = false;

    if (event.key === "Enter" && !event.shiftKey && !meta) {
      if (continueList()) event.preventDefault();
    }
  });

  var INDENT = "  ";

  function indent(outdent) {
    var value = editor.value;
    var start = editor.selectionStart;
    var end = editor.selectionEnd;

    if (start === end && !outdent) {
      replaceRange(start, end, INDENT);
      return;
    }
    var bounds = lineBounds(value, start, end);
    var lines = value.slice(bounds.from, bounds.to).split("\n");
    var delta = 0;
    var firstDelta = 0;
    var next = lines
      .map(function (line, index) {
        if (outdent) {
          var match = /^[ \t]{1,2}/.exec(line);
          var removed = match ? match[0].length : 0;
          delta -= removed;
          if (index === 0) firstDelta = -removed;
          return line.slice(removed);
        }
        if (line === "") return line;
        delta += INDENT.length;
        if (index === 0) firstDelta = INDENT.length;
        return INDENT + line;
      })
      .join("\n");
    // Clamped for the same reason the heading cycle is: outdenting a line
    // the selection starts ON removes characters BEFORE `start`, and an
    // unclamped `start + firstDelta` reaches into the line above.
    var from = Math.max(start + firstDelta, bounds.from);
    replaceRange(bounds.from, bounds.to, next, from, Math.max(end + delta, from));
  }

  // Returns true when it handled the Enter itself.
  var LIST_ITEM = /^(\s*)([-*+]|(\d+)([.)]))(\s+)(\[[ xX]\]\s+)?/;

  function continueList() {
    if (editor.selectionStart !== editor.selectionEnd) return false;
    var value = editor.value;
    var caret = editor.selectionStart;
    var from = value.lastIndexOf("\n", caret - 1) + 1;
    var line = value.slice(from, caret);
    var match = LIST_ITEM.exec(line);
    if (!match) return false;

    // An empty item means "I'm done with this list" -- the universal
    // behaviour. Pressing Enter on `- ` clears the marker instead of laying
    // down another empty one the author then has to delete.
    if (line.length === match[0].length) {
      replaceRange(from, caret, "");
      return true;
    }
    var indentText = match[1];
    var space = match[5];
    var marker = match[3] ? String(parseInt(match[3], 10) + 1) + match[4] : match[2];
    // A task item continues as an UNCHECKED task, never as a copy of a
    // checked one -- carrying `[x]` forward would tick a box nobody ticked.
    var task = match[6] ? "[ ] " : "";
    replaceRange(caret, caret, "\n" + indentText + marker + space + task);
    return true;
  }

  // -- `[[` completion ------------------------------------------------------

  var list = document.getElementById("wiki-complete");
  var mirror = null;
  var matches = [];
  var active = 0;
  var trigger = null; // { from, embed }

  function completionOpen() {
    return list && !list.hidden;
  }

  function closeCompletion() {
    if (!list) return;
    list.hidden = true;
    list.textContent = "";
    editor.removeAttribute("aria-activedescendant");
    trigger = null;
  }

  // Scans back from the caret for an unclosed `[[`. Bounded: a `[[` further
  // back than one line is not a link the author is in the middle of typing,
  // and scanning the whole document on every keystroke would make a large
  // page's typing latency depend on its length.
  function findTrigger() {
    var value = editor.value;
    var caret = editor.selectionStart;
    if (caret !== editor.selectionEnd) return null;
    var floor = Math.max(0, value.lastIndexOf("\n", caret - 1) + 1);
    var open = value.lastIndexOf("[[", caret - 1);
    if (open < floor) return null;
    var between = value.slice(open + 2, caret);
    if (between.indexOf("]]") !== -1 || between.indexOf("[") !== -1 || between.indexOf("\n") !== -1) return null;
    return { from: open + 2, embed: open > 0 && value[open - 1] === "!", query: between };
  }

  function basename(path) {
    var cut = path.lastIndexOf("/");
    return cut === -1 ? path : path.slice(cut + 1);
  }

  function stripMd(path) {
    return path.slice(-3) === ".md" ? path.slice(0, -3) : path;
  }

  // How many entries share each basename, counted ONCE per list rather than
  // rescanned per candidate. The straightforward version of `insertionFor`
  // below walked the whole list for every path it was asked about, inside a
  // loop over that same list -- O(n**2) on every keystroke, which is 12,769
  // steps on this project's own 113-page vault and 25 million on a 5,000-page
  // one, in the keystroke handler.
  function basenameCounts(all) {
    var counts = Object.create(null);
    for (var i = 0; i < all.length; i++) {
      var name = basename(all[i]);
      counts[name] = (counts[name] || 0) + 1;
    }
    return counts;
  }

  var PAGE_TWINS = basenameCounts(WIKI_PAGE_PATHS);
  // Reassigned when an upload lands (see `uploadOne`), which is why the
  // completion path reads it through the variable rather than closing over
  // the object it held at load.
  var ASSET_TWINS = basenameCounts(WIKI_ASSET_PATHS);

  // What actually gets typed into the document. The SHORTEST form that still
  // resolves: this renderer indexes path suffixes, so a bare basename is a
  // valid link whenever exactly one page has it -- and the full path is
  // needed, unambiguously, when more than one does. Writing the full path
  // always would be safe and would also fill every note with
  // `folder/sub/Name` where the vault's own convention is `[[Name]]`.
  function insertionFor(path, counts) {
    var name = basename(path);
    return counts[name] === 1 ? name : path;
  }

  function candidates(query, embed) {
    var pool = embed ? WIKI_ASSET_PATHS.concat(WIKI_PAGE_PATHS) : WIKI_PAGE_PATHS;
    var needle = query.toLowerCase();
    var scored = [];
    for (var i = 0; i < pool.length; i++) {
      var path = pool[i];
      var isPage = path.slice(-3) === ".md";
      // Pages are linked without the `.md` and attachments with their
      // extension -- the two forms the renderer resolves, and the two forms
      // that read correctly back in the document.
      var shown = isPage ? stripMd(insertionFor(path, PAGE_TWINS)) : insertionFor(path, ASSET_TWINS);
      if (!needle) {
        scored.push({ text: shown, path: path, rank: 2 });
        continue;
      }
      var haystack = shown.toLowerCase();
      var at = haystack.indexOf(needle);
      if (at === -1) {
        // A match on the folder part still counts, so `[[proj` can find
        // `projects/Roadmap` -- it just ranks below a name match.
        if (path.toLowerCase().indexOf(needle) === -1) continue;
        scored.push({ text: shown, path: path, rank: 3 });
        continue;
      }
      scored.push({ text: shown, path: path, rank: at === 0 ? 0 : 1 });
    }
    scored.sort(function (a, b) {
      if (a.rank !== b.rank) return a.rank - b.rank;
      if (a.text.length !== b.text.length) return a.text.length - b.text.length;
      return a.text < b.text ? -1 : a.text > b.text ? 1 : 0;
    });
    return scored.slice(0, 12);
  }

  // The caret's pixel position, measured by laying the same text out in a
  // hidden div that copies every property affecting how a textarea wraps.
  // There is no API for this; a textarea exposes no range geometry.
  var MIRRORED = [
    "boxSizing",
    "width",
    "paddingTop",
    "paddingRight",
    "paddingBottom",
    "paddingLeft",
    "borderTopWidth",
    "borderRightWidth",
    "borderBottomWidth",
    "borderLeftWidth",
    "fontFamily",
    "fontSize",
    "fontWeight",
    "fontStyle",
    "letterSpacing",
    "fontVariantLigatures",
    "lineHeight",
    "textIndent",
    "textTransform",
    "wordSpacing",
    "tabSize",
  ];

  function caretPoint() {
    if (!mirror) {
      mirror = document.createElement("div");
      mirror.className = "editor-caret-mirror";
      mirror.setAttribute("aria-hidden", "true");
      editor.parentNode.appendChild(mirror);
    }
    var style = window.getComputedStyle(editor);
    for (var i = 0; i < MIRRORED.length; i++) mirror.style[MIRRORED[i]] = style[MIRRORED[i]];
    mirror.style.whiteSpace = "pre-wrap";
    mirror.style.overflowWrap = style.overflowWrap;

    mirror.textContent = editor.value.slice(0, editor.selectionStart);
    var marker = document.createElement("span");
    // A non-empty marker, because a zero-width span has no offsetTop to read.
    marker.textContent = editor.value.slice(editor.selectionStart) || ".";
    mirror.appendChild(marker);

    var lineHeight = parseFloat(style.lineHeight) || parseFloat(style.fontSize) * 1.4;
    return {
      top: editor.offsetTop + marker.offsetTop - editor.scrollTop + lineHeight,
      left: editor.offsetLeft + marker.offsetLeft,
    };
  }

  function paintCompletion() {
    list.textContent = "";
    for (var i = 0; i < matches.length; i++) {
      var row = document.createElement("div");
      row.className = "editor-complete-row" + (i === active ? " is-active" : "");
      row.id = "wiki-complete-" + i;
      row.setAttribute("role", "option");
      row.setAttribute("aria-selected", i === active ? "true" : "false");
      row.dataset.index = String(i);
      // textContent, not innerHTML: a page path may contain `<`, and the
      // whole point of the completion list is that it shows real page names.
      row.textContent = matches[i].text;
      list.appendChild(row);
    }
    editor.setAttribute("aria-activedescendant", "wiki-complete-" + active);
  }

  function openCompletion() {
    if (!list) return;
    trigger = findTrigger();
    if (!trigger) {
      closeCompletion();
      return;
    }
    matches = candidates(trigger.query, trigger.embed);
    if (!matches.length) {
      closeCompletion();
      return;
    }
    active = 0;
    paintCompletion();
    var point = caretPoint();
    list.style.top = point.top + "px";
    // Shown first, then placed: the list has no width to measure while it is
    // `hidden`, and without the width there is nothing to keep its right edge
    // inside the editor. A caret near the end of a long line would otherwise
    // put it partly off the pane.
    list.style.left = "0px";
    list.hidden = false;
    var room = editor.offsetLeft + editor.offsetWidth - list.offsetWidth;
    list.style.left = Math.max(editor.offsetLeft, Math.min(point.left, room)) + "px";
  }

  function acceptCompletion() {
    if (!trigger || !matches.length) return;
    var chosen = matches[active];
    var caret = editor.selectionStart;
    var value = editor.value;
    // Swallow a `]]` the author (or a bracket-matching habit) already typed,
    // rather than leaving `[[Name]]]]`.
    var tail = value.slice(caret, caret + 2) === "]]" ? caret + 2 : caret;
    var text = chosen.text + "]]";
    replaceRange(trigger.from, tail, text, trigger.from + text.length, trigger.from + text.length);
    closeCompletion();
  }

  function handleCompletionKey(event) {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      active = (active + (event.key === "ArrowDown" ? 1 : matches.length - 1)) % matches.length;
      paintCompletion();
      return true;
    }
    if (event.key === "Enter" || event.key === "Tab") {
      event.preventDefault();
      acceptCompletion();
      return true;
    }
    if (event.key === "Escape") {
      event.preventDefault();
      closeCompletion();
      return true;
    }
    return false;
  }

  if (list) {
    list.addEventListener("mousedown", function (event) {
      // mousedown, not click: click fires after the textarea has already lost
      // focus, and `replaceRange` needs the selection still intact.
      var row = event.target.closest(".editor-complete-row");
      if (!row) return;
      event.preventDefault();
      active = Number(row.dataset.index);
      acceptCompletion();
    });
    editor.addEventListener("blur", closeCompletion);
  }

  // -- attachment upload ----------------------------------------------------

  // Three ways in, because they are three different habits and a person has
  // exactly one of them: drop a file on the editor, paste one from the
  // clipboard (which is how a screenshot arrives -- there is no file on disk
  // to drop), or press the button and pick. All three land here.
  var uploadInput = document.getElementById("wiki-upload-input");
  var uploadSeq = 0;

  function uploadable(file) {
    var name = file.name || "";
    var dot = name.lastIndexOf(".");
    var ext = dot === -1 ? "" : name.slice(dot).toLowerCase();
    return WIKI_UPLOAD_EXTENSIONS.indexOf(ext) !== -1;
  }

  // Inserted at the caret and swapped for the embed when the upload lands.
  // Deliberately NOT `![[uploading name]]`: that is a real embed of a file
  // that does not exist, so the preview would render a "No such attachment"
  // notice for every second a file is in flight -- an error the author is
  // being shown for doing the thing correctly. Square brackets with no
  // following `(...)` are literal text in markdown, so this renders as
  // itself and says what it is.
  function placeholderFor(file) {
    return "[uploading " + (file.name || "file") + "\u2026 #" + ++uploadSeq + "]";
  }

  // Swaps `token` for `text` wherever it currently sits. Searched rather
  // than remembered by offset: uploads are async and the author keeps
  // typing, so the offset the placeholder was written at is stale by the
  // time it comes back. Gone entirely (they deleted it) is a normal outcome
  // and means the upload is simply not referenced -- `/orphan-assets`
  // reports it, which is that endpoint's job.
  function swapPlaceholder(token, text) {
    var at = editor.value.indexOf(token);
    if (at === -1) return false;
    replaceRange(at, at + token.length, text, at + text.length, at + text.length);
    return true;
  }

  function uploadOne(file) {
    if (!uploadable(file)) {
      notify("Cannot attach " + (file.name || "that file") + " — this wiki shows: " + WIKI_UPLOAD_EXTENSIONS.join(" "));
      return;
    }
    if (file.size > WIKI_UPLOAD_MAX_BYTES) {
      notify(
        (file.name || "That file") + " is " + Math.round(file.size / 1e6) + " MB; the limit is " +
          Math.round(WIKI_UPLOAD_MAX_BYTES / 1e6) + " MB."
      );
      return;
    }
    // Cleared here, so a fresh attempt starts from silence rather than
    // showing the previous file's complaint next to this file's progress.
    clearNotice();
    var token = placeholderFor(file);
    var caret = editor.selectionStart;
    replaceRange(caret, editor.selectionEnd, token);

    var form = new FormData();
    form.append("file", file, file.name);
    // The same name the save will carry; blank means the wiki's default author.
    var author = document.getElementById("wiki-author").value.trim();
    var headers = author ? { "X-Wiki-Author": authorHeaderValue(author) } : {};
    fetch("/assets", { method: "POST", headers: headers, body: form })
      .then(function (response) {
        return response.json().then(function (data) {
          return { ok: response.ok, status: response.status, data: data };
        });
      })
      .then(function (result) {
        if (!result.ok) {
          swapPlaceholder(token, "");
          notify(result.data.detail || "Upload failed (" + result.status + ")");
          return;
        }
        swapPlaceholder(token, result.data.embed);
        // The completion list is a snapshot taken when this screen loaded,
        // and this just changed what it is a snapshot OF. Without these two
        // lines the file the author uploaded a moment ago is the one file
        // `![[` cannot suggest.
        WIKI_ASSET_PATHS.push(result.data.path);
        ASSET_TWINS = basenameCounts(WIKI_ASSET_PATHS);
        // Said only when it happened, and said plainly: an upload never
        // overwrites (attachments have no history, so overwriting one
        // destroys it), so a colliding name comes back renamed -- and the
        // file the author may have meant to replace is still the one every
        // existing embed points at.
        if (result.data.renamed) {
          notify("Saved as " + result.data.path + " — a file of that name already existed.");
        } else {
          clearNotice();
        }
      })
      .catch(function (error) {
        swapPlaceholder(token, "");
        notify("Upload failed: " + error.message);
      });
  }

  function uploadAll(files) {
    if (!WIKI_UPLOAD_ENABLED) return;
    for (var i = 0; i < files.length; i++) uploadOne(files[i]);
  }

  if (WIKI_UPLOAD_ENABLED) {
    // `dragover` must preventDefault or the browser navigates away to the
    // dropped file -- losing the unsaved page, which is the worst outcome
    // available on this screen.
    var depth = 0;
    editor.addEventListener("dragover", function (event) {
      event.preventDefault();
      event.dataTransfer.dropEffect = "copy";
    });
    // Counted, not toggled: dragging across a child element fires `leave`
    // for the one being left before `enter` for the one being entered, so a
    // boolean flickers the highlight off mid-drag.
    editor.addEventListener("dragenter", function (event) {
      event.preventDefault();
      depth++;
      editor.classList.add("is-drop-target");
    });
    editor.addEventListener("dragleave", function () {
      if (--depth <= 0) {
        depth = 0;
        editor.classList.remove("is-drop-target");
      }
    });
    editor.addEventListener("drop", function (event) {
      event.preventDefault();
      depth = 0;
      editor.classList.remove("is-drop-target");
      var files = event.dataTransfer && event.dataTransfer.files;
      if (!files || !files.length) return;
      // Drop moves the caret in every browser EXCEPT where it doesn't, and
      // the embed has to land where the author aimed. `caretRangeFromPoint`
      // is not available for textareas, so the honest answer is: put it
      // where the caret already is, which is where they were typing.
      uploadAll(files);
    });

    // Paste: a screenshot has no file on disk to drop, so this is the only
    // way it can arrive. Only intercepted when the clipboard actually
    // carries files -- pasting TEXT must stay ordinary paste, undo included.
    editor.addEventListener("paste", function (event) {
      var data = event.clipboardData;
      if (!data || !data.files || !data.files.length) return;
      var files = [];
      for (var i = 0; i < data.files.length; i++) {
        if (uploadable(data.files[i])) files.push(data.files[i]);
      }
      if (!files.length) return;
      event.preventDefault();
      uploadAll(files);
    });

    if (uploadInput) {
      uploadInput.addEventListener("change", function () {
        uploadAll(uploadInput.files);
        // Cleared, so picking the SAME file twice in a row fires `change`
        // the second time -- it does not, otherwise, and the button looks
        // broken exactly when someone is retrying.
        uploadInput.value = "";
      });
      var uploadButton = document.querySelector('button[data-md="attach"]');
      if (uploadButton) {
        uploadButton.addEventListener("click", function (event) {
          event.preventDefault();
          uploadInput.click();
        });
      }
    }
  }

  // -- live preview ---------------------------------------------------------

  var status = document.getElementById("wiki-preview-status");
  var timer = null;
  var inFlight = null;
  var seq = 0;
  var mermaidAsked = false;

  // The floor, and what the delay is until a render has been timed.
  var DEBOUNCE_MS = 400;
  // The ceiling, so a pathological vault cannot make the preview feel dead.
  var MAX_DEBOUNCE_MS = 2000;
  var debounce = DEBOUNCE_MS;

  // Why this adapts rather than sitting at 400 ms. A render is O(vault): it
  // walks every page path to resolve `[[links]]`, and an UNRESOLVED one --
  // which is what a link to a page you are about to write is -- additionally
  // pulls the frontmatter alias index, reading every page in the vault.
  // Measured through the real app: on this project's own 113-page vault a
  // render is 22-41 ms, but on a synthetic 1,200-page one a document with a
  // resolved link is 31 ms and the same document with an unresolved link is
  // 183 ms. That is server CPU, in the single process that also serves every
  // reader (AGENTS.md: "One worker, one process, per WIKI_ROOT"), and it is
  // spent again on every pause in typing. Keeping the next wait at four
  // times the last render's cost bounds the editor's duty cycle at ~25% of
  // one core no matter how large the vault gets, without slowing down the
  // small-vault case this constant was chosen for.
  function reprice(elapsedMs) {
    debounce = Math.min(MAX_DEBOUNCE_MS, Math.max(DEBOUNCE_MS, Math.round(elapsedMs * 4)));
  }

  // The status line has two kinds of writer and they are not equals.
  //
  // `say` is TRANSIENT -- the render cycle's own "Rendering…" and back to
  // nothing. `notify` is a message the AUTHOR HAS TO READ: an upload was
  // refused, or a file was stored under a different name than they asked
  // for. Before this split they shared one function and the render always
  // won, because it runs on a 400 ms debounce after the very keystroke (or
  // the very insertion) that produced the message: dropping a `.zip` showed
  // "Cannot attach…" for a few hundred milliseconds and then "Rendering…"
  // wiped it. Measured live -- the refusal was on screen, and gone before it
  // could be read, which is the same as never having been shown.
  //
  // So a notice OUTLIVES renders, and the render's own idle state restores
  // it instead of clearing it.
  var notice = "";

  function say(message) {
    if (status) status.textContent = message;
  }

  function notify(message) {
    notice = message;
    say(message);
  }

  function clearNotice() {
    notice = "";
    say("");
  }

  function afterRender(flags) {
    // A chip the preview just rendered can only be OPENED if this response
    // carried the Office dialog. The gate that decides that asks whether the
    // VAULT holds any Office attachment (edit_page.html), which for the
    // backend this app ships is exactly the condition under which a chip can
    // render at all -- so the two normally agree and this says nothing.
    //
    // They can still disagree, on a backend that cannot enumerate
    // attachments: `asset_paths()` answers None there, and the renderer's
    // degrade for that embeds the target verbatim, chip and all. That is the
    // case this exists for. Without it the author gets something that looks
    // like a button, does nothing when clicked, and explains nothing.
    //
    // Re-asserted on every render that still contains a chip rather than
    // latched after the first one: `render()` clears the status line on each
    // success, so a one-shot notice would flash and be gone by the next
    // keystroke -- which is to say, gone before it was read.
    if (flags.needs_office && !WIKI_OFFICE_READY) {
      // Derived from this render rather than remembered, which is why it
      // writes through `say` and not `notify`: it must disappear on its own
      // the moment the chip leaves the document. It is written after the
      // idle restore below, so it wins over a standing notice while it
      // applies -- a chip that cannot open is the more urgent of the two.
      say("Attachment previews open after you save and reopen this page.");
    }
    // KaTeX ships on this page unconditionally (see edit_page.html) but is
    // `defer`red from a CDN, so it may not have arrived yet. Its own onload
    // renders whatever is in this element at that moment, which is why the
    // first preview needs nothing here.
    if (flags.needs_katex && typeof window.renderMathInElement === "function") {
      window.renderMathInElement(preview);
    }
    if (!flags.needs_mermaid) return;
    if (typeof mermaid !== "undefined") {
      window.wikiRenderMermaid(preview);
      return;
    }
    // 3.5 MB, fetched only when a preview actually contains a diagram and
    // only once per editing session -- the same gate view_page applies, moved
    // to the one moment the editor can know the answer. Until it lands the
    // diagram shows as its own source, which is the no-JS rendering.
    if (mermaidAsked) return;
    mermaidAsked = true;
    var script = document.createElement("script");
    script.src = "/static/vendor/mermaid.min.js";
    script.addEventListener("load", function () {
      window.wikiRenderMermaid(preview);
    });
    script.addEventListener("error", function () {
      say("Diagram rendering is unavailable (the mermaid bundle did not load).");
    });
    document.head.appendChild(script);
  }

  // Bytes, not `.length`: the server's cap counts UTF-8 and this has to
  // agree with it, or a Korean page would be refused by a check that thought
  // it was well under. `TextEncoder` is the only exact way to ask.
  var encoder = typeof TextEncoder === "function" ? new TextEncoder() : null;

  function tooLargeToPreview(text) {
    // Falls back to the byte-count ceiling (UTF-8 is at most 4 bytes per code
    // unit for anything a textarea holds) where TextEncoder is missing, so
    // the check degrades to "conservative", never to "off".
    var bytes = encoder ? encoder.encode(text).length : text.length * 4;
    return bytes > WIKI_PREVIEW_BYTE_CAP;
  }

  function render() {
    if (!preview) return;
    // Checked here rather than left to the server's 422: over the cap, every
    // keystroke would otherwise ship a megabyte to be rejected. The author is
    // told once, the pane keeps its last good render, and SAVING is
    // untouched -- edit_save.js talks to a route with a much larger cap.
    if (tooLargeToPreview(editor.value)) {
      // `say`, not `notify`, and the difference matters in both directions.
      // This is DERIVED from the current content, like the Office line: this
      // branch is reached on every debounced render while the page is over
      // the cap, so it re-asserts itself; and the moment the author deletes
      // enough for a render to go through, the idle `say(notice)` below is
      // what takes it back off the screen. As a sticky notice it would
      // survive the very fix it asked for.
      say("This page is too large to preview live. Saving still works.");
      return;
    }
    var mine = ++seq;
    if (inFlight) inFlight.abort();
    var controller = typeof AbortController === "function" ? new AbortController() : null;
    inFlight = controller;
    var startedAt = Date.now();
    say("Rendering…");

    fetch("/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content: editor.value, path: WIKI_PAGE_PATH }),
      signal: controller ? controller.signal : undefined,
    })
      .then(function (response) {
        return response.json().then(function (data) {
          return { ok: response.ok, status: response.status, data: data };
        });
      })
      .then(function (result) {
        // A response that is no longer the newest is dropped rather than
        // painted: `fetch` gives no ordering guarantee, and a slow render of
        // an older draft landing after a fast render of a newer one would
        // show the author text they have already changed.
        if (mine !== seq) return;
        inFlight = null;
        reprice(Date.now() - startedAt);
        if (!result.ok) {
          // textContent: this is the server's own `detail` string, and a
          // failed render is not a licence to put its body in the DOM.
          say(result.data.detail || "Preview failed (" + result.status + ")");
          return;
        }
        // The standing notice, not blank: an upload refusal written a
        // moment ago has to survive the render that this keystroke also
        // triggered. Blank is simply the case where there is no notice.
        say(notice);
        preview.innerHTML = result.data.html;
        // After the paint, so the notice `afterRender` may write survives
        // the `say("")` above rather than being cleared by it.
        afterRender(result.data);
      })
      .catch(function (error) {
        if (error && error.name === "AbortError") return;
        if (mine !== seq) return;
        inFlight = null;
        // The last good preview is deliberately left on screen. A blank pane
        // would read as "your document renders to nothing", which is a
        // different and much more alarming claim than "I could not reach the
        // server just now".
        say("Preview unavailable — showing the last render.");
      });
  }

  function schedule() {
    if (timer) clearTimeout(timer);
    timer = setTimeout(render, debounce);
  }

  editor.addEventListener("input", function () {
    schedule();
    openCompletion();
  });
  // Moving the caret changes whether a `[[` is being typed, but never changes
  // what the document renders to -- so this opens the completion list without
  // scheduling a render.
  editor.addEventListener("click", openCompletion);
  editor.addEventListener("keyup", function (event) {
    if (!(event.key.indexOf("Arrow") === 0 || event.key === "Home" || event.key === "End")) return;
    // ArrowUp/ArrowDown while the list is open moved the SELECTION, not the
    // caret -- `handleCompletionKey` called preventDefault on them. Reopening
    // here would rebuild the list and reset the highlight to the first row,
    // so pressing Down and then Enter inserted row 0 no matter how far down
    // the author had arrowed. Confirmed live (Playwright) before this guard:
    // Down, Enter on a four-row list inserted the first row every time.
    if (completionOpen() && (event.key === "ArrowUp" || event.key === "ArrowDown")) return;
    openCompletion();
  });

  // Proportional, and one-directional. Syncing both ways needs a
  // "who moved last" flag and still fights the user on a page whose two
  // sides have very different heights; the author is scrolling the source,
  // and the preview is what follows.
  var syncing = false;
  editor.addEventListener("scroll", function () {
    if (!preview || syncing) return;
    syncing = true;
    var span = editor.scrollHeight - editor.clientHeight;
    var ratio = span > 0 ? editor.scrollTop / span : 0;
    preview.scrollTop = ratio * (preview.scrollHeight - preview.clientHeight);
    window.requestAnimationFrame(function () {
      syncing = false;
    });
  });

  // The pane must not start empty: an author who opens an existing page and
  // scrolls without typing would otherwise be told, by a blank pane, that
  // their page renders to nothing.
  render();
})();
