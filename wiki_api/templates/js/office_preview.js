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
      })
      .catch(function () {
        if (!dialog.open || opener !== anchor) return;
        fail("This preview could not be loaded. The file itself can still be downloaded.");
      });
  }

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
