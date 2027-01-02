// Asks POST /check-links whether anything in `content` points nowhere, and
// -- if so -- lets the author confirm before saving. Returns false only if
// they choose to go back and fix it.
//
// Warn, never block: a page full of red links is a valid document and
// sometimes a deliberate one (links to pages about to be written next), so
// the decision stays with the author. What this removes is the case where
// nobody found out at all -- the linkBrain import turned 550 links red in
// one pass and nothing noticed, because at the HTTP layer every one of
// those documents was perfectly valid.
//
// A failure here (network blip, endpoint unavailable) resolves to "no
// complaint" rather than propagating: this is an advisory check, and
// blocking a real save because an advisory check couldn't run would be a
// strictly worse outcome than saving a page with a broken link in it.
async function confirmUnresolvedLinks(content) {
  let unresolved;
  try {
    const resp = await fetch('/check-links', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({content, path: WIKI_PAGE_PATH}),
    });
    if (!resp.ok) return true;
    unresolved = (await resp.json()).unresolved;
  } catch (e) {
    return true;
  }
  if (!unresolved || unresolved.length === 0) return true;
  const shown = unresolved.slice(0, 10).map((t) => '  \u2022 ' + t).join('\n');
  const more = unresolved.length > 10 ? '\n  \u2026 and ' + (unresolved.length - 10) + ' more' : '';
  return window.confirm(
    'These links point to pages that do not exist:\n\n' + shown + more +
    '\n\nThat is fine if you meant it. Save anyway?',
  );
}

// Where this browser remembers the last name typed into the editor's own
// "Your name" field. It prefills THE FIELD on the next edit and does
// nothing else -- see edit_page.html's comment on that input for why a
// remembered name never reaches a request on its own.
const WIKI_AUTHOR_KEY = 'wiki:editor:author';

// The author's name, encoded the one way an HTTP header value can carry it.
//
// A header value is a ByteString, so `fetch` REJECTS anything above U+00FF
// outright -- before a request goes out, not on the server. Measured:
// `new Headers({'X-Wiki-Author': '홍길동'})` throws
//   TypeError: Failed to construct 'Headers': String contains non ISO-8859-1 code point
// That is not a corner case for this deployment, it is the ordinary case:
// a Korean team typing Korean names.
//
// So the name goes out as its UTF-8 BYTES, one byte per code unit -- the
// exact bytes `curl -H "X-Wiki-Author: 홍길동"` already puts on the wire --
// and `dependencies._fix_latin1_mojibake()` turns them back into the name
// on arrival, because it already had to for those clients. That is the
// whole reason this fix needs no server change.
//
// Do NOT "simplify" this into a plain assignment. It looks identical for
// an ASCII name and it breaks saving outright for every other one, which
// on this deployment means it breaks for the team's own names first.
function authorHeaderValue(name) {
  return Array.from(new TextEncoder().encode(name), (b) => String.fromCharCode(b)).join('');
}

// Puts a remembered name back INTO the field on load, and only when the
// field is empty. Guarded at every step: this runs at top level in the one
// `<script>` that also carries mermaid_init.js and editor.js, so anything
// that throws here takes the whole editor down with it -- and
// `localStorage` throws outright, not returns null, in a browser set to
// block site data.
function restoreWikiAuthor() {
  const field = document.getElementById('wiki-author');
  if (!field || field.value) return;
  try { field.value = window.localStorage.getItem(WIKI_AUTHOR_KEY) || ''; } catch (e) {}
}

// A new page's name is the author's to choose. Everything that reads
// WIKI_PAGE_PATH follows: the preview, the link check and the save.
const wikiName = document.getElementById('wiki-name');
if (wikiName) {
  wikiName.addEventListener('input', () => {
    const name = wikiName.value.trim();
    if (name) WIKI_PAGE_PATH = /\.md$/i.test(name) ? name : name + '.md';
    wikiName.setCustomValidity(name ? '' : 'Give the page a name.');
  });
}

async function saveWikiPage() {
  if (wikiName && !wikiName.value.trim()) {
    wikiName.value = '';
    wikiName.reportValidity();
    return;
  }
  const content = document.getElementById('wiki-editor').value;
  const message = document.getElementById('wiki-message').value;
  // `.trim()` so a field holding only spaces counts as blank rather than
  // committing a whitespace author name into history forever.
  const author = document.getElementById('wiki-author').value.trim();
  if (!(await confirmUnresolvedLinks(content))) return;
  const headers = {'Content-Type': 'application/json'};
  // Sent only when there is a name. An absent header and an empty one both
  // resolve to the default author in `get_author()`, so sending it unconditionally
  // would work -- it isn't, so that a save with the field left blank looks
  // on the wire exactly like every other client that had no name to send.
  if (author) headers['X-Wiki-Author'] = authorHeaderValue(author);
  if (WIKI_PAGE_VERSION === null) {
    headers['If-None-Match'] = '*';  // create-only: refuse if someone else created this page first
  } else {
    headers['If-Match'] = JSON.stringify(WIKI_PAGE_VERSION);  // RFC 7232 entity-tag = quoted-string
  }
  // Wrapped in try/catch -- found auditing this in round 36. `fetch()`
  // itself REJECTS (doesn't resolve to a Response at all) on a
  // network-level failure -- a dropped connection, an ad blocker/
  // extension, a corporate proxy, a transient DNS blip -- distinct from
  // every HTTP-status-based outcome the branches below already handle.
  // Before this fix, that rejection propagated out of this function as
  // an uncaught `TypeError` (verified live: "Failed to fetch" in the
  // console), with no `alert()`, no `dialog` event, nothing -- the page
  // just sat on the edit screen with zero indication anything went
  // wrong. Ironic given this function's OWN 412-branch comment already
  // explains why leaving a save failure unclear is exactly the wrong
  // outcome to risk: the user's edits aren't lost (still in the
  // textarea), but they have no way to tell the save didn't happen and
  // may navigate away believing it succeeded.
  try {
    const resp = await fetch('/pages/' + WIKI_PAGE_PATH.split('/').map(encodeURIComponent).join('/'), {
      method: 'PUT',
      headers: headers,
      body: JSON.stringify({content, message}),
    });
    if (resp.ok) {
      // Remembered only after a save this name actually went out on, and
      // remembered only to prefill the field next time. Storing the empty
      // string when the field was cleared is deliberate: blanking the box
      // is how someone tells this browser to stop offering a name.
      try { window.localStorage.setItem(WIKI_AUTHOR_KEY, author); } catch (e) {}
      window.location.href = wikiPageUrl(WIKI_PAGE_PATH);
    } else if (resp.status === 412 && wikiName) {
      alert('A page named "' + wikiName.value.trim() + '" already exists. Choose another name; your text is still here.');
      wikiName.focus();
    } else if (resp.status === 412) {
      // A precondition failure specifically means someone else's edit (or
      // create) landed since this editor was opened -- a plain "Save
      // failed" would leave the user thinking it was a transient/server
      // error and encourage exactly the wrong fix (just retry, silently
      // clobbering the other edit anyway). Named explicitly so the user
      // knows to reload and reconcile instead.
      alert(
        'This page was changed by someone else since you started editing. ' +
        'Reload the page to see the latest version, then re-apply your changes.',
      );
    } else {
      const errBody = await resp.json().catch(() => ({}));
      alert('Save failed: ' + (errBody.detail || resp.status));
    }
  } catch (e) {
    alert('Save failed: ' + e.message + ' -- your edits are still in the editor, check your connection and try again.');
  }
}

restoreWikiAuthor();
