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

async function saveWikiPage() {
  const content = document.getElementById('wiki-editor').value;
  const message = document.getElementById('wiki-message').value;
  if (!(await confirmUnresolvedLinks(content))) return;
  const headers = {'Content-Type': 'application/json'};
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
      window.location.href = '/wiki/' + WIKI_PAGE_PATH.split('/').map(encodeURIComponent).join('/');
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
