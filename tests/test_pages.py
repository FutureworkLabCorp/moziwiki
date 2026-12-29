"""HTTP-level tests for the /pages API (GPC-188)."""

from pathlib import Path

import pytest

from moziwiki.storage.exceptions import StorageAccessError
from moziwiki.storage.local import LocalFileStorage


def test_get_non_utf8_page_returns_422_not_500(client, tmp_path: Path):
    """Regression test for a round-4 audit finding: GET /pages/{path} for a
    page whose .md file isn't valid UTF-8 text used to crash with an
    unhandled 500 (read_page() didn't catch UnicodeDecodeError). Now mapped
    to PageEncodingError -> 422 (resource identifiable, content
    unprocessable) via moziwiki/errors.py."""
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "bad.md").write_bytes(b"\xff\xfe binary junk, not valid utf-8")

    resp = client.get("/pages/bad.md")
    assert resp.status_code == 422


def test_root_that_is_a_regular_file_returns_clean_500(client, tmp_path: Path):
    """Regression test for a confirmed round-6 audit finding, HTTP layer:
    before this fix, a file-shaped WIKI_ROOT made GET /pages silently
    return an empty list (indistinguishable from "no pages yet") instead
    of a clear server-misconfiguration error, and a write returned a 400
    that wrongly blamed the client-supplied page path."""
    (tmp_path / "wiki").write_text("I'm a file, not a directory")

    resp = client.get("/pages")
    assert resp.status_code == 500
    assert isinstance(resp.json()["detail"], str)


def test_write_page_content_triggering_simplercs_bug_returns_a_clean_422(client):
    """Regression test for a confirmed round-6 audit finding: this exact
    ordinary, non-adversarial content used to crash write_page() with an
    unmapped pydantic ValidationError (PageRead(author=None, ...) against
    non-Optional str fields) instead of any JSON error shape this API
    normally produces -- see moziwiki/storage/local.py's write_page for
    the SimpleRCS HEAD-detection bug this defends against.

    A 422 rather than round 6's 500 since round 56: the request is now
    refused BEFORE the commit instead of being detected after it, so
    nothing is written and a reworded save succeeds. That makes this the
    client's request to fix, which is what 422 says and 500 does not --
    and 500 is the status a retry-on-5xx client is most likely to throw
    straight back at a write the server deliberately refused.

    The `detail` has to name the offending FIELD, because this app's own
    editor alerts that string verbatim (`templates/js/edit_save.js`) and
    "content" is the difference between an author who can find the
    problem and one who cannot."""
    resp = client.put(
        "/pages/oncall.md",
        json={"content": "Reach out to whoever @admin is on call this week.\n", "message": "initial"},
    )
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert isinstance(detail, str)
    assert "content" in detail
    # The page must not have been created -- with corrupted content, or
    # at all.
    assert client.get("/pages/oncall.md").status_code == 404


def test_a_page_whose_author_header_cannot_be_stored_is_refused_and_not_created(client):
    """Round 56. `X-Wiki-Author` lands in the same SimpleRCS block as the
    content and can carry the same block-header marker on its own -- an
    ordinary display name is enough ("whoever @admin"). The refusal has
    to name `author`, since the content in this request is fine and an
    author told to rephrase their text would be looking in the wrong
    place."""
    resp = client.put(
        "/pages/notes.md",
        json={"content": "an entirely ordinary page\n", "message": "initial"},
        headers={"X-Wiki-Author": "whoever @admin"},
    )
    assert resp.status_code == 422
    assert "author" in resp.json()["detail"]
    assert client.get("/pages/notes.md").status_code == 404


def test_an_ordinary_at_mention_is_still_saved_normally(client):
    """Round 56 guard: the refusal above must stay narrow. An "@mention"
    is ordinary prose in a wiki and only becomes a marker when the word
    immediately before it ends in "ver"/"version" -- so the overwhelmingly
    common case must be completely unaffected. Measured against the live
    vault this ships with: 0 of its 113 pages are refused."""
    resp = client.put(
        "/pages/team.md",
        json={"content": "Reach out to @admin for help.\n", "message": "initial"},
    )
    assert resp.status_code == 201
    assert client.get("/pages/team.md").json()["content"] == "Reach out to @admin for help.\n"


def test_validation_error_detail_is_a_plain_string_not_fastapis_error_list(client):
    """Regression test for a round-5 audit finding: FastAPI's default
    RequestValidationError handler returns
    {"detail": [{"type":..., "loc":..., "msg":..., "input":...}, ...]} --
    structurally different from every other error this API produces (404/
    400/412/422-PageEncodingError all use {"detail": <string>}), so a
    client couldn't uniformly read `detail` as a display string (this
    app's own edit-page JS does exactly that -- see routers/views.py's
    saveWikiPage()). moziwiki/errors.py now normalizes FastAPI's own
    validation-error shape to match."""
    resp = client.put("/pages/x.md", json={"content": "x" * 20_000_001})  # over PageWriteRequest's content cap
    assert resp.status_code == 422
    assert isinstance(resp.json()["detail"], str)


def test_author_header_over_length_limit_is_422(client):
    """Regression test for a round-5 audit finding: X-Wiki-Author had no
    length limit at all, unlike PageWriteRequest.message (capped at 2000),
    despite both being persisted identically into the same permanent
    SimpleRCS history entry and displayed the same way everywhere."""
    resp = client.put(
        "/pages/hello.md",
        json={"content": "x"},
        headers={"X-Wiki-Author": "a" * 201},
    )
    assert resp.status_code == 422


def test_author_header_within_length_limit_is_accepted(client):
    resp = client.put(
        "/pages/hello.md",
        json={"content": "x"},
        headers={"X-Wiki-Author": "a" * 200},
    )
    assert resp.status_code == 201


def test_author_header_with_a_control_character_is_422(client):
    # Regression test for a confirmed MEDIUM round-41 audit finding:
    # storage/local.py's _normalize_rel_path()/config.py's Settings both
    # already reject a control character for page paths/WIKI_ROOT, but
    # X-Wiki-Author (get_author(), dependencies.py) only ever checked
    # length -- an unauthenticated client could embed a raw ANSI/C0
    # terminal escape sequence (e.g. ESC 0x1b) that gets durably
    # committed into the page's permanent .srcs history and echoed back
    # verbatim in every JSON response, dangerous for any admin who
    # directly inspects the .srcs file (a documented, intended workflow)
    # or any CLI client rendering this API's JSON in a terminal.
    raw = b"\x1b[31mFAKE-ADMIN-MESSAGE\x1b[0m"
    header_value = raw.decode("latin-1")  # exactly what curl/requests/httpx send for these literal bytes
    resp = client.put("/pages/hello.md", json={"content": "x"}, headers={"X-Wiki-Author": header_value})
    assert resp.status_code == 422
    assert "control character" in resp.json()["detail"]


def test_content_and_message_with_a_control_character_are_422(client):
    # Companion to the test above: the identical injection reachable via
    # the JSON body directly (no header-grammar trick needed at all --
    # "" is completely ordinary, valid JSON) for PageWriteRequest's
    # content and message fields.
    resp = client.put(
        "/pages/hello.md",
        json={"content": "hello", "message": "\x1b[2J\x1b[H\x1b]0;pwned\x07innocuous message"},
    )
    assert resp.status_code == 422
    assert "control character" in resp.json()["detail"]

    resp2 = client.put("/pages/hello.md", json={"content": "hello \x07 world"})
    assert resp2.status_code == 422
    assert "control character" in resp2.json()["detail"]


def test_content_and_message_with_newlines_and_tabs_are_still_accepted(client):
    # Regression guard: the fix above must not break ordinary, legitimate
    # multi-line markdown content or commit messages -- \n and \t are not
    # dangerous control characters, unlike ESC/BEL/etc.
    resp = client.put(
        "/pages/hello.md",
        json={"content": "line1\nline2\n\tindented\n", "message": "a multi\nline commit message"},
    )
    assert resp.status_code == 201
    assert resp.json()["content"] == "line1\nline2\n\tindented\n"
    assert resp.json()["message"] == "a multi\nline commit message"


def test_author_header_with_a_bidi_override_character_is_422(client):
    # Regression test for a confirmed MEDIUM round-42 audit finding: the
    # round-41 control-character check above only covered ASCII C0/DEL --
    # RIGHT-TO-LEFT OVERRIDE (U+202E), the "Trojan Source"/CVE-2021-42574
    # filename/text-spoofing primitive (reverses the VISUAL rendering of
    # everything after it, with no change to the real bytes), sailed
    # through unfiltered, since it's neither < 0x20 nor == 0x7F. An
    # unauthenticated client could set an author name that displays
    # completely differently from its real content everywhere this app
    # shows it (page-list/history/recent-changes/graph screens), durably
    # (no "amend a past commit's metadata" operation exists).
    # Raw (bytes, bytes) header tuples, not a plain str dict -- same
    # reasoning as test_author_header_with_non_ascii_utf8_bytes_is_not_
    # mojibake_corrupted below: RLO's raw UTF-8 bytes decode to Latin-1
    # codepoints outside ASCII range, which httpx's own client-side
    # header encoding (defaults to ASCII for a plain str value) would
    # reject before the request is even sent -- bypassing that lets this
    # test reproduce exactly what a real non-Python HTTP client sends on
    # the wire, and what Starlette's Latin-1 header decoding (the same
    # round-15 mojibake mechanism) then hands get_author().
    headers = [
        (b"x-wiki-author", "evil‮pwned".encode()),
        (b"content-type", b"application/json"),
    ]
    resp = client.put("/pages/hello.md", headers=headers, json={"content": "x"})
    assert resp.status_code == 422
    assert "control character" in resp.json()["detail"]


def test_content_and_message_with_a_bidi_override_or_unicode_line_break_are_422(client):
    # Companion to the test above: the same widened check applies to
    # content/message (schemas.py's _has_dangerous_control_character),
    # via the shared config._is_unsafe_control_or_bidi_codepoint()
    # predicate -- RLO (U+202E) and Unicode LINE SEPARATOR (U+2028) both
    # rejected, even though neither is \n/\t (the only two exceptions this
    # field's deliberately narrower policy allows).
    resp = client.put("/pages/hello.md", json={"content": "hello ‮ world"})
    assert resp.status_code == 422
    assert "control character" in resp.json()["detail"]

    resp2 = client.put("/pages/hello.md", json={"content": "hello", "message": "line1 line2"})
    assert resp2.status_code == 422
    assert "control character" in resp2.json()["detail"]


def test_content_and_message_with_windows_style_crlf_line_endings_are_accepted(client):
    # Regression test for a confirmed MEDIUM round-43 audit finding: the
    # \n/\t allow-list above was missing \r (0x0D) -- Windows-style CRLF
    # line endings, a completely ordinary, non-malicious content shape
    # (Windows Notepad, many Windows markdown editors, browsers/tools
    # with core.autocrlf-style normalization, copy-paste from a Windows
    # app) -- so any content/message containing a bare \r was
    # unconditionally rejected with a 422, with no documented workaround.
    # This also directly contradicted markup.py's own _FRONTMATTER_RE
    # (r"\A---\r?\n...\r?\n(?:---|\.\.\.)[ \t]*\r?\n?"), which explicitly
    # anticipates \r?\n but could never actually be reached with a real
    # \r via the public write API before this fix.
    #
    # Round 47 narrowed what "accepted" means, and this test with it.
    # ACCEPTED is still the whole point -- a 422 here is the round-43
    # regression -- but CRLF is no longer a STORAGE format: content is
    # folded to LF on the way into SimpleRCS, because its reverse-delta
    # cannot represent a `\r` and silently reconstructs the wrong bytes
    # (sometimes another version's content entirely) for every non-HEAD
    # version of a page that contains one. See `_without_cr`'s docstring.
    #
    # This assertion used to read `== "line1\r\nline2\r\n"`, and it was
    # pinning an artifact: the PUT response echoed stored HEAD while
    # `read_page()` has always returned every page through `read_text()`'s
    # universal-newline translation, so a GET of this very page answered
    # `"line1\nline2\n"` on the line after this one passed. The two API
    # halves contradicted each other; they now agree.
    resp = client.put(
        "/pages/hello.md",
        json={"content": "line1\r\nline2\r\n", "message": "Fixed typo\r\nSecond line"},
    )
    assert resp.status_code == 201
    assert resp.json()["content"] == "line1\nline2\n"
    # The commit MESSAGE is untouched by the fold, and does not need to be:
    # it lands in the `.srcs` log header, never in a delta payload, so it
    # round-trips a `\r` verbatim (measured, round 47).
    assert resp.json()["message"] == "Fixed typo\r\nSecond line"
    # What the write API accepts, every read API must now agree on.
    assert client.get("/pages/hello.md").json()["content"] == "line1\nline2\n"

    # CRLF-delimited frontmatter specifically -- the exact shape
    # _FRONTMATTER_RE anticipates -- must now be reachable end-to-end.
    resp2 = client.put(
        "/pages/frontmatter-crlf.md",
        json={"content": "---\r\ntitle: Hello\r\n---\r\nbody text\r\n"},
    )
    assert resp2.status_code == 201


def test_author_header_with_non_ascii_utf8_bytes_is_not_mojibake_corrupted(client):
    """Regression test for a confirmed major round-15 audit finding:
    per the HTTP/ASGI wire format, header values are decoded as Latin-1
    by Starlette's Headers class -- not a Starlette bug, just what the
    spec says the bytes mean. A client that sends a non-ASCII author name
    as literal UTF-8 bytes (exactly what curl/requests/most non-browser
    HTTP clients do by default, with no client-side ASCII-safety check)
    got each UTF-8 byte decoded as its own separate Latin-1 codepoint --
    silent mojibake, durably committed to SimpleRCS history with no way
    to recover the original name afterward. Uses raw (bytes, bytes)
    header tuples, not a plain str dict, specifically to bypass httpx's
    own client-side UnicodeEncodeError safety net and reproduce exactly
    what a real non-Python HTTP client sends on the wire."""
    headers = [
        (b"x-wiki-author", "한글".encode()),
        (b"content-type", b"application/json"),
    ]
    resp = client.put("/pages/mojibake-test.md", headers=headers, json={"content": "hello world"})
    assert resp.status_code == 201
    assert resp.json()["author"] == "한글"

    # Durably persisted, not just reflected back from the request.
    resp2 = client.get("/pages/mojibake-test.md")
    assert resp2.json()["author"] == "한글"


def test_author_header_with_plain_ascii_is_unaffected_by_mojibake_fix(client):
    """Regression guard: the Latin-1-bytes-to-UTF-8 recovery fix above
    must be a no-op for the overwhelmingly common ASCII-only case (it
    round-trips through the same encode/decode with no visible effect)."""
    resp = client.put("/pages/ascii-author.md", json={"content": "x"}, headers={"X-Wiki-Author": "alice"})
    assert resp.status_code == 201
    assert resp.json()["author"] == "alice"


def test_author_header_length_limit_is_checked_after_mojibake_recovery_not_before(client):
    """Regression test for a confirmed major round-16 audit finding: the
    200-character cap used to be a declarative `Header(max_length=200)`
    constraint, enforced by FastAPI BEFORE the mojibake-recovery fix
    (round 15) ever ran -- so it measured the wrong, byte-inflated
    string. A non-ASCII author name sent as raw UTF-8 bytes (exactly the
    client population the mojibake fix targets) has each multi-byte
    character decoded into that many separate Latin-1 characters before
    validation -- for a 3-byte-per-character script like Korean, a
    genuinely reasonable 70-character name (210 raw bytes) was wrongly
    rejected with a 422 that measured the mojibake artifact's length, not
    the real name's."""
    headers = [
        (b"x-wiki-author", ("김" * 70).encode()),  # 70 real chars, 210 UTF-8 bytes
        (b"content-type", b"application/json"),
    ]
    resp = client.put("/pages/korean-author.md", headers=headers, json={"content": "x"})
    assert resp.status_code == 201
    assert resp.json()["author"] == "김" * 70


def test_author_header_length_limit_still_rejects_a_genuinely_long_name(client):
    """Regression guard: the fix above must not accidentally stop
    enforcing the cap altogether -- a name whose REAL (post-recovery)
    length exceeds 200 must still be rejected."""
    resp = client.put(
        "/pages/too-long-author.md",
        json={"content": "x"},
        headers={"X-Wiki-Author": "a" * 201},
    )
    assert resp.status_code == 422


def test_create_page_returns_201_with_etag(client):
    resp = client.put("/pages/notes/hello.md", json={"content": "Hello\n", "message": "initial"})
    assert resp.status_code == 201
    body = resp.json()
    assert body["path"] == "notes/hello.md"
    assert body["version"] == "1.0"
    assert body["content"] == "Hello\n"
    assert resp.headers["etag"] == '"1.0"'  # RFC 7232: entity-tag = quoted-string


def test_update_existing_page_returns_200_and_bumps_version(client):
    client.put("/pages/hello.md", json={"content": "v1\n"})
    resp = client.put("/pages/hello.md", json={"content": "v2\n"}, headers={"If-Match": "*"})
    assert resp.status_code == 200
    assert resp.json()["version"] == "1.1"


def test_two_concurrent_unconditional_creates_do_not_both_report_201(permissive_client, monkeypatch):
    # Regression test for a confirmed MEDIUM round-39 audit finding: this
    # route used to derive created-vs-updated via a SEPARATE
    # storage.page_exists(path) call made BEFORE storage.write_page(...)
    # -- two independent, non-atomic calls -- so two concurrent
    # unconditional PUTs (no If-Match/If-None-Match, the normal default
    # this app's own Edit-and-Save button sends) to the same brand-new
    # path could both observe "doesn't exist yet" and both get told 201
    # Created, even though the second one, in reality, silently
    # overwrote the first's freshly-created content -- misleading a
    # client into believing its content is the one now live when it just
    # clobbered someone else's page, with no hint a collision happened.
    import threading

    from moziwiki.storage.local import LocalFileStorage

    barrier = threading.Barrier(2)
    real_write_page = LocalFileStorage.write_page

    def synchronized_write_page(self, path, content, **kwargs):
        barrier.wait(timeout=5)
        return real_write_page(self, path, content, **kwargs)

    monkeypatch.setattr(LocalFileStorage, "write_page", synchronized_write_page)

    results = {}

    def do_put(name, content):
        r = permissive_client.put("/pages/race.md", json={"content": content}, headers={"X-Wiki-Author": name})
        results[name] = r.status_code

    t1 = threading.Thread(target=do_put, args=("A", "content-from-A\n"))
    t2 = threading.Thread(target=do_put, args=("B", "content-from-B\n"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    # Exactly one of the two must report 201 (whichever's write() call
    # actually observed the page not existing yet); the other must
    # correctly report 200, since by the time its write ran, the page
    # already existed.
    assert sorted(results.values()) == [200, 201], results


def test_a_second_unconditional_write_is_refused_outright_by_default(client):
    """The round-39 fix above made the SECOND writer's status code honest
    (200, not a lying 201) but it still overwrote the first writer's page.
    With `require_write_preconditions` on -- the default since -- that
    write does not happen at all: 428, and the first writer's content is
    still there. `permissive_client` above keeps the older guarantee
    pinned for deployments that turn the setting off (bulk import)."""
    assert client.put("/pages/race.md", json={"content": "from-A\n"}).status_code == 201

    second = client.put("/pages/race.md", json={"content": "from-B\n"})

    assert second.status_code == 428
    assert client.get("/pages/race.md").json()["content"] == "from-A\n"


def test_read_page(client):
    client.put("/pages/hello.md", json={"content": "hi\n", "message": "m"}, headers={"X-Wiki-Author": "alice"})
    resp = client.get("/pages/hello.md")
    assert resp.status_code == 200
    body = resp.json()
    assert body["content"] == "hi\n"
    assert body["author"] == "alice"
    assert resp.headers["etag"] == '"1.0"'


def test_read_missing_page_is_404(client):
    assert client.get("/pages/missing.md").status_code == 404


def test_list_pages(client):
    client.put("/pages/a.md", json={"content": "a"})
    client.put("/pages/dir/b.md", json={"content": "b"})
    resp = client.get("/pages")
    assert resp.status_code == 200
    assert {p["path"] for p in resp.json()} == {"a.md", "dir/b.md"}


def test_history_is_newest_first(client):
    client.put("/pages/hello.md", json={"content": "v1\n", "message": "first"})
    client.put("/pages/hello.md", json={"content": "v2\n", "message": "second"}, headers={"If-Match": "*"})
    resp = client.get("/pages/hello.md/history")
    assert resp.status_code == 200
    assert [h["version"] for h in resp.json()] == ["1.1", "1.0"]


def test_history_limit_respects_positive_values(client):
    for i in range(5):
        # Only the first call creates the page; the four after it are
        # updates, and an update carries a precondition (see
        # Settings.require_write_preconditions).
        client.put(
            "/pages/hello.md",
            json={"content": f"v{i}\n"},
            headers={"If-Match": "*"} if i else None,
        )
    resp = client.get("/pages/hello.md/history", params={"limit": 2})
    assert resp.status_code == 200
    assert len(resp.json()) == 2


@pytest.mark.parametrize("bad_limit", [0, -1, -100])
def test_history_limit_zero_or_negative_is_422(client, bad_limit):
    # limit=0/negative used to pass straight through to SimpleRCS.log(),
    # whose own `if limit and len(history) >= limit: break` guard treats
    # 0 as "unlimited" (falsy, so the break condition never fires) and any
    # negative value as "stop after the first entry" (truthy, and
    # `len >= negative_number` is immediately true) -- neither is a value
    # a caller could sensibly mean, so this should be a normal 422 instead
    # of one of those two silently-surprising behaviors.
    client.put("/pages/hello.md", json={"content": "v1\n"})
    resp = client.get("/pages/hello.md/history", params={"limit": bad_limit})
    assert resp.status_code == 422
    # Regression check for a confirmed round-37 audit finding: the 422
    # handler's field name used to keep the "query." location prefix for a
    # query-param failure (e.g. "query.limit: ...") while stripping the
    # equivalent "body." prefix for a body-field failure -- the same kind
    # of information, kept for one location and dropped for the others.
    # This query-param error's detail must read exactly like a body
    # error's does: "<field>: <message>", no location prefix at all.
    assert resp.json()["detail"].startswith("limit:")


def test_history_of_a_live_page_with_no_srcs_history_yet_is_200_empty_not_404(client, tmp_path: Path):
    # Regression test for a confirmed round-20 audit finding: GET
    # /pages/{path}/history 404'd "Page not found" for a page whose LIVE
    # .md file exists on disk but has no .srcs history yet (e.g. placed
    # directly under WIKI_ROOT -- a normal, first-class state this app's
    # own docs explicitly support), even though GET /pages/{path} for the
    # SAME path at the SAME moment correctly 200s, and the page is
    # simultaneously listed in GET /pages -- a genuine cross-endpoint
    # inconsistency.
    (tmp_path / "wiki").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "direct.md").write_text("hello world, placed directly on disk\n")

    assert client.get("/pages/direct.md").status_code == 200
    assert "direct.md" in {p["path"] for p in client.get("/pages").json()}

    resp = client.get("/pages/direct.md/history")
    assert resp.status_code == 200
    assert resp.json() == []


def test_get_specific_version(client):
    # `If-Match: "*"` on the second write -- found auditing this in round
    # 47. Without it that PUT is refused 428 (require_write_preconditions
    # defaults on), so version 1.0 was the ONLY version and the live page
    # was still `v1`: the assertion below held whether or not this route
    # honoured the version in the path at all. The sibling test just below
    # was updated when the default flipped; this one was missed.
    client.put("/pages/hello.md", json={"content": "v1\n"})
    assert client.put("/pages/hello.md", json={"content": "v2\n"}, headers={"If-Match": "*"}).status_code == 200
    assert client.get("/pages/hello.md").json()["content"] == "v2\n"  # the live page really has moved on

    resp = client.get("/pages/hello.md/versions/1.0")
    assert resp.status_code == 200
    assert resp.json()["content"] == "v1\n"


def test_get_specific_version_has_an_etag_matching_that_version(client):
    # Regression test for a confirmed LOW round-43 audit finding:
    # GET /pages/{path}/versions/{version} returns the exact same
    # PageRead shape (including its own `version` field) as GET/PUT
    # /pages/{path}, but unlike those two sibling endpoints -- which both
    # treat this as a deliberate, documented feature (see
    # _ETAG_RESPONSE_HEADER's own docstring, routers/pages.py) -- it never
    # set an ETag response header at all. A client fetching a specific
    # historical version (e.g. to re-PUT it as a revert) had no ETag to
    # build a conditional If-Match/If-None-Match request from without a
    # SEPARATE GET /pages/{path} call against the LIVE page instead.
    client.put("/pages/hello.md", json={"content": "v1\n"})
    client.put("/pages/hello.md", json={"content": "v2\n"}, headers={"If-Match": "*"})

    resp = client.get("/pages/hello.md/versions/1.0")
    assert resp.status_code == 200
    # The ETag must reflect the REQUESTED historical version (1.0), not
    # the live page's current version (1.1).
    assert resp.headers["etag"] == '"1.0"'

    live_resp = client.get("/pages/hello.md")
    assert live_resp.headers["etag"] == '"1.1"'


def test_get_missing_version_is_404(client):
    client.put("/pages/hello.md", json={"content": "v1\n"})
    assert client.get("/pages/hello.md/versions/9.9").status_code == 404


def test_get_version_of_never_created_page_is_404(client):
    # Distinct from test_get_missing_version_is_404 above: that's an
    # unknown *version* of a page that exists; this is a page that was
    # never created at all (get_version's other PageNotFoundError branch --
    # was uncovered at the HTTP layer, per the round-4 audit).
    assert client.get("/pages/never-created.md/versions/1.0").status_code == 404


def test_diff_between_versions(client):
    client.put("/pages/hello.md", json={"content": "line1\n"})
    client.put("/pages/hello.md", json={"content": "line1\nline2\n"}, headers={"If-Match": "*"})
    resp = client.get("/pages/hello.md/diff", params={"a": "1.0", "b": "1.1"})
    assert resp.status_code == 200
    assert "line2" in resp.json()["diff"]


def test_diff_hunk_header_has_a_newline_before_the_first_body_line(client):
    """Regression test for a confirmed HIGH round-34 audit finding: the
    pinned `simple_rcs` dependency's `SimpleRCS.diff()` calls
    `difflib.unified_diff(..., lineterm="")`, which does NOT append a
    trailing newline to the "@@ -N,M +N,M @@" hunk-header line (unlike
    the "---"/"+++" file headers) -- so the raw diff text used to glue
    the header directly onto the very next line with zero separating
    newline (e.g. "@@ -1,3 +1,3 @@-# Hello\\n" instead of "@@ -1,3 +1,3
    @@\\n-# Hello\\n"). Downstream, _render_diff_lines() (routers/views.py)
    splits on lines, so the merged text was misclassified as one gray,
    uncolored hunk-header span -- if the swallowed first line was a
    REMOVAL, it displayed with zero red diff-del styling, indistinguishable
    from inert header text. This must be fixed for REAL diff_versions()
    output, not a hand-constructed well-formed diff string (which the
    existing _render_diff_lines unit tests use and which masks this exact
    bug)."""
    client.put("/pages/hello.md", json={"content": "# Hello\n\nSome [[World]] link and a #tag/sub tag.\n"})
    client.put("/pages/hello.md", json={"content": "# Hello v2\n\nUpdated body.\n"}, headers={"If-Match": "*"})

    resp = client.get("/pages/hello.md/diff", params={"a": "1.0", "b": "1.1"})
    assert resp.status_code == 200
    diff = resp.json()["diff"]

    # The hunk header must be its own line, separate from the body.
    assert "@@ -1,3 +1,3 @@\n" in diff
    assert "@@ -1,3 +1,3 @@-" not in diff

    # The removed first line must survive as its own, separately-visible
    # "-# Hello" row -- not silently absorbed into the header text.
    lines = diff.splitlines()
    assert "-# Hello" in lines


def test_diff_single_line_hunk_header_also_has_a_newline(client):
    """Regression guard for the fix above: the 1-line-hunk header form
    ("@@ -N +N @@", no comma-separated line COUNT) must be fixed
    identically to the multi-line form."""
    client.put("/pages/abc.md", json={"content": "abc\n"})
    client.put("/pages/abc.md", json={"content": "abcd\n"}, headers={"If-Match": "*"})

    resp = client.get("/pages/abc.md/diff", params={"a": "1.0", "b": "1.1"})
    diff = resp.json()["diff"]
    assert "@@ -1 +1 @@\n" in diff
    assert "-abc" in diff.splitlines()


def test_diff_of_never_created_page_is_404(client):
    resp = client.get("/pages/never-created.md/diff", params={"a": "1.0", "b": "1.1"})
    assert resp.status_code == 404


def test_diff_reports_the_canonical_path_not_a_symlink_alias(client, tmp_path: Path):
    # Regression test for a confirmed minor round-22 audit finding: since
    # round 21, storage._normalize_rel_path() returns the RESOLVED,
    # canonical path for a page reached through an internal-alias symlink
    # (e.g. root/mirror.md -> root/notes/foo.md, both inside root -- an
    # ordinary, supported scenario per storage/local.py's own module
    # docstring), specifically so every endpoint reports one consistent
    # identity -- GET /pages/{path}/versions/{version} already does, but
    # GET /pages/{path}/diff built its response from the raw, un-
    # normalized URL path parameter instead, leaking the alias name while
    # every sibling endpoint for the identical physical page reported the
    # canonical one.
    client.put("/pages/notes/foo.md", json={"content": "hello world", "message": "init"})
    client.put("/pages/notes/foo.md", json={"content": "hello world v2", "message": "edit"}, headers={"If-Match": "*"})

    root = tmp_path / "wiki"
    (root / "mirror.md").symlink_to(root / "notes" / "foo.md")

    version_resp = client.get("/pages/mirror.md/versions/1.0")
    assert version_resp.json()["path"] == "notes/foo.md"

    diff_resp = client.get("/pages/mirror.md/diff", params={"a": "1.0", "b": "1.1"})
    assert diff_resp.status_code == 200
    assert diff_resp.json()["path"] == "notes/foo.md"


def test_diff_calls_storage_diff_versions_exactly_once_not_twice_independently(client, tmp_path: Path, monkeypatch):
    # Regression test for a confirmed MEDIUM round-41 audit finding,
    # CLOSED COMPLETELY (not just narrowed further) in round 42.
    #
    # Round 41: `diff_versions()` (routers/pages.py) used to call
    # `get_version(path, a)` (to learn the canonical path for the
    # response) and then separately call `storage.diff_versions(path, a,
    # b)` with the SAME raw, un-normalized `path` -- each independently
    # re-resolving the alias symlink via its own fresh filesystem
    # `resolve()` call (storage/local.py's `_normalize_rel_path()`), with
    # no lock spanning both calls. Round 41 fixed this by resolving the
    # alias once and reusing that canonical path for the second call --
    # but the two calls still acquired the per-page lock SEPARATELY,
    # leaving a narrower (but still real) window where a symlink planted
    # at the ALREADY-canonical location between the two lock acquisitions
    # could still make them resolve to two different physical pages.
    #
    # Round 42: `diff_versions()` (storage/local.py) now returns a `Diff`
    # (canonical path + diff text together, see that dataclass's own
    # docstring), so the router makes exactly ONE storage call for the
    # whole operation -- `get_version()` is no longer called by this
    # route AT ALL -- closing the race completely rather than narrowing
    # it further, since there is only ever ONE lock acquisition now.
    # Verified here directly (not just black-box, the way the sibling
    # test above already covers the single-resolution-is-correct output)
    # by spying on the storage instance's own `diff_versions()` AND
    # `get_version()` methods.
    from moziwiki.dependencies import _local_storage

    client.put("/pages/notes/foo.md", json={"content": "hello world", "message": "init"})
    client.put("/pages/notes/foo.md", json={"content": "hello world v2", "message": "edit"}, headers={"If-Match": "*"})

    root = tmp_path / "wiki"
    (root / "mirror.md").symlink_to(root / "notes" / "foo.md")

    storage = _local_storage(str(root), ".srcs", "auto", "RCS")
    diff_versions_calls: list[str] = []
    get_version_calls: list[str] = []
    original_diff_versions = storage.diff_versions
    original_get_version = storage.get_version

    def _diff_versions_spy(path: str, version_a: str, version_b: str):
        diff_versions_calls.append(path)
        return original_diff_versions(path, version_a, version_b)

    def _get_version_spy(path: str, version: str):
        get_version_calls.append(path)
        return original_get_version(path, version)

    monkeypatch.setattr(storage, "diff_versions", _diff_versions_spy)
    monkeypatch.setattr(storage, "get_version", _get_version_spy)

    diff_resp = client.get("/pages/mirror.md/diff", params={"a": "1.0", "b": "1.1"})
    assert diff_resp.status_code == 200
    assert diff_resp.json()["path"] == "notes/foo.md"
    # Exactly ONE diff_versions() call (internally resolving the alias
    # itself), and get_version() never called at all -- confirms the
    # two-separate-storage-calls pattern round 41 only narrowed is now
    # gone entirely.
    assert diff_versions_calls == ["mirror.md"]
    assert get_version_calls == []


def test_pages_path_405_allow_header_lists_get_put_and_delete(client):
    # End-to-end regression test for a confirmed MEDIUM round-41 audit
    # finding -- see tests/test_errors.py's own throwaway-app test for the
    # general mechanism this fix relies on; this confirms it against the
    # real, real /pages/{path} route this app actually ships (GET/PUT/
    # DELETE all separately decorated in routers/pages.py -- exactly the
    # shape that used to leak only the first-registered route's own
    # methods, "GET", into a 405's Allow header).
    resp = client.post("/pages/foo.md", json={"content": "x"})
    assert resp.status_code == 405
    allowed = {m.strip() for m in resp.headers["allow"].split(",")}
    assert allowed == {"GET", "PUT", "DELETE"}


def test_delete_then_read_is_404_but_history_survives(client):
    client.put("/pages/hello.md", json={"content": "v1\n"})
    resp = client.delete("/pages/hello.md", headers={"X-Wiki-Author": "alice", "If-Match": "*"})
    assert resp.status_code == 204
    assert client.get("/pages/hello.md").status_code == 404

    history = client.get("/pages/hello.md/history").json()
    assert history[0]["message"] == "[deleted]"
    assert history[0]["author"] == "alice"


def test_delete_missing_page_is_404(client):
    assert client.delete("/pages/missing.md").status_code == 404


def test_delete_204_response_has_no_content_type_header(client):
    # Regression test for a confirmed LOW round-39 audit finding:
    # delete_page() (status_code=204, -> None) had no response_class
    # override, so FastAPI fell back to its default JSONResponse for
    # building the response object even though there's no body -- the
    # route sent an empty body (correct) but still emitted a
    # `Content-Type: application/json` header, diverging from this same
    # route's own generated OpenAPI schema (which correctly documents no
    # `content`/media-type at all for this 204).
    client.put("/pages/hello.md", json={"content": "v1\n"})
    resp = client.delete("/pages/hello.md", headers={"If-Match": "*"})
    assert resp.status_code == 204
    assert resp.content == b""
    assert "content-type" not in resp.headers


def test_delete_with_stale_if_match_is_412_and_page_survives(client):
    # Regression test for a confirmed major round-19 audit finding:
    # DELETE had no If-Match precondition support at all, unlike PUT --
    # any DELETE unconditionally removed the current live page regardless
    # of what version the caller actually intended to delete, so a
    # second editor's concurrent edit the deleting client never saw could
    # be silently discarded with zero protection.
    v1 = client.put("/pages/hello.md", json={"content": "v1\n"}).json()
    client.put("/pages/hello.md", json={"content": "v2\n"}, headers={"If-Match": f'"{v1["version"]}"'})

    resp = client.delete(
        "/pages/hello.md",
        headers={"X-Wiki-Author": "carol", "If-Match": f'"{v1["version"]}"'},
    )
    assert resp.status_code == 412  # see test_if_match_rejects_stale_version's comment on 412 vs 409
    assert resp.json()["current_version"] == "1.1"
    assert client.get("/pages/hello.md").json()["content"] == "v2\n"  # untouched


def test_delete_with_fresh_if_match_succeeds(client):
    written = client.put("/pages/hello.md", json={"content": "v1\n"}).json()
    resp = client.delete("/pages/hello.md", headers={"If-Match": f'"{written["version"]}"'})
    assert resp.status_code == 204
    assert client.get("/pages/hello.md").status_code == 404


def test_delete_with_if_match_wildcard_succeeds(client):
    client.put("/pages/hello.md", json={"content": "v1\n"})
    resp = client.delete("/pages/hello.md", headers={"If-Match": "*"})
    assert resp.status_code == 204


def test_delete_without_if_match_is_refused_by_default(client):
    """Deleting a page you never read discards someone else's work exactly as
    thoroughly as overwriting it -- more so, since there is no new content
    left behind for anyone to notice the loss from. 428, page survives."""
    client.put("/pages/hello.md", json={"content": "v1\n"})

    resp = client.delete("/pages/hello.md")

    assert resp.status_code == 428
    assert client.get("/pages/hello.md").status_code == 200


def test_delete_without_if_match_is_still_unconditional(permissive_client):
    """The pre-428 behaviour, pinned for deployments that turn the setting
    off (bulk import). `permissive_client`, not `client` -- see conftest.

    Regression guard from round 21, still valid under that configuration:
    the If-Match work must not have changed the unconditional case."""
    client = permissive_client
    client.put("/pages/hello.md", json={"content": "v1\n"})
    resp = client.delete("/pages/hello.md")
    assert resp.status_code == 204


def test_delete_with_if_match_against_a_never_existed_page_is_412_not_404(client):
    # Regression test for a confirmed major round-21 audit finding: DELETE
    # raised a plain 404 for ANY If-Match value against a page that has
    # never existed, instead of RFC 7232's required 412 -- PUT gets this
    # exact case right (see test_if_match_rejects_stale_version and
    # friends), but DELETE never examined if_match at all before its own
    # unconditional "page not found" check fired first.
    resp = client.delete("/pages/ghost.md", headers={"If-Match": '"1.0"'})
    assert resp.status_code == 412
    assert resp.json()["current_version"] is None

    resp = client.delete("/pages/ghost2.md", headers={"If-Match": "*"})
    assert resp.status_code == 412


def test_delete_with_if_match_against_a_soft_deleted_page_is_412_not_404(client):
    # Regression test for the same round-21 finding's soft-deleted-page
    # case -- mirrors test_if_match_wildcard_rejects_a_soft_deleted_page's
    # already-correct PUT behavior for the identical resource state.
    client.put("/pages/hello.md", json={"content": "v1\n"})
    # soft-delete: live file gone, tombstone in history
    client.delete("/pages/hello.md", headers={"If-Match": "*"})

    resp = client.delete("/pages/hello.md", headers={"If-Match": "*"})
    assert resp.status_code == 412

    # Unconditional (no If-Match) is unchanged: still a plain 404.
    resp = client.delete("/pages/hello.md")
    assert resp.status_code == 404


def test_if_match_rejects_stale_version(client):
    client.put("/pages/hello.md", json={"content": "v1\n"})
    resp = client.put("/pages/hello.md", json={"content": "v2\n"}, headers={"If-Match": "0.9"})
    # 412 Precondition Failed, not 409 -- regression test for a round-5
    # audit finding. RFC 7232 §4.2 mandates 412 for a false If-Match/
    # If-None-Match on a non-GET/HEAD request; this used to (incorrectly)
    # return 409, which RFC 7232 reserves for a conflict the server
    # discovers on its own, not one the client's own stated precondition
    # revealed.
    assert resp.status_code == 412
    assert resp.json()["current_version"] == "1.0"


def test_if_match_accepts_current_version(client):
    client.put("/pages/hello.md", json={"content": "v1\n"})
    resp = client.put("/pages/hello.md", json={"content": "v2\n"}, headers={"If-Match": "1.0"})
    assert resp.status_code == 200


def test_if_match_wildcard_accepts_any_existing_version(client):
    # Regression test for a confirmed round-8 audit finding: RFC 7232
    # §3.1's If-Match "*" means "succeed if the resource currently has any
    # representation" -- used to be compared as a literal string against
    # the real version and rejected with 412 instead.
    client.put("/pages/hello.md", json={"content": "v1\n"})
    resp = client.put("/pages/hello.md", json={"content": "v2\n"}, headers={"If-Match": "*"})
    assert resp.status_code == 200


def test_if_match_wildcard_rejects_a_soft_deleted_page(client):
    # Regression test for a confirmed round-10 audit finding: If-Match:*
    # used to incorrectly succeed against a soft-deleted page (silently
    # resurrecting it) since current_version came from history HEAD
    # (delete_page's tombstone), not live-file existence.
    client.put("/pages/hello.md", json={"content": "v1\n"})
    client.delete("/pages/hello.md", headers={"If-Match": "*"})
    assert client.get("/pages/hello.md").status_code == 404

    resp = client.put("/pages/hello.md", json={"content": "resurrected!\n"}, headers={"If-Match": "*"})
    assert resp.status_code == 412
    assert client.get("/pages/hello.md").status_code == 404  # still not recreated


def test_if_none_match_star_rejects_existing_page(client):
    client.put("/pages/hello.md", json={"content": "v1\n"})
    resp = client.put("/pages/hello.md", json={"content": "v2\n"}, headers={"If-None-Match": "*"})
    assert resp.status_code == 412  # see test_if_match_rejects_stale_version's comment on 412 vs 409


def test_if_none_match_star_allows_new_page(client):
    resp = client.put("/pages/hello.md", json={"content": "v1\n"}, headers={"If-None-Match": "*"})
    assert resp.status_code == 201


def test_path_traversal_never_succeeds(client):
    # httpx/Starlette normalize ".." out of URLs before routing in most
    # cases, so this mainly proves the request never reaches a 2xx either
    # way. See test_local_storage.py for a test that exercises the
    # validator itself with a raw ".." segment.
    resp = client.put("/pages/../../etc/passwd.md", json={"content": "pwned"})
    assert resp.status_code in (400, 404)


def test_path_must_end_with_md(client):
    assert client.put("/pages/notes/hello.txt", json={"content": "x"}).status_code == 400


@pytest.mark.parametrize("bad_body", [b"{", b"[1,2,", b"not json"])
def test_malformed_json_body_gets_a_clean_detail_not_a_garbled_byte_offset(client, bad_body):
    # Regression test for a confirmed LOW round-40 audit finding:
    # _handle_validation_error()'s field-name construction strips 5 known
    # `loc` location kinds (body/query/path/header/cookie) to build a
    # clean "field: message" string -- but for a malformed-JSON body,
    # pydantic reports `loc = ("body", N)` where N is an INTEGER BYTE
    # OFFSET into the raw body, not a field name. That integer isn't one
    # of the five known kinds, so it survived the filter and became the
    # "field" half of the message verbatim -- a nonsensical
    # "1: JSON decode error" that reads as if "1" were a field/header
    # name.
    resp = client.put("/pages/foo.md", headers={"Content-Type": "application/json"}, content=bad_body)
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail.startswith("request body is not valid JSON:"), detail
    # No stray leading digit (the byte offset) anywhere near the front of
    # the message, the exact shape of the original bug.
    assert not detail[0].isdigit()


def test_malformed_json_body_error_does_not_affect_ordinary_field_validation(client):
    # Regression guard: the fix above must not affect the normal,
    # well-formed-JSON-but-wrong-field-type case.
    resp = client.put("/pages/foo.md", json={"content": 123})
    assert resp.status_code == 422
    assert resp.json()["detail"].startswith("content:")


def test_hidden_segment_rejected(client):
    assert client.put("/pages/.srcs/evil.md", json={"content": "x"}).status_code == 400


def test_srcs_suffixed_segment_rejected_and_does_not_permanently_block_the_real_page(client):
    # Regression test for a confirmed HIGH round-40 audit finding:
    # unauthenticated, permanent page-name denial-of-service. A page
    # literally named "X.md.srcs/anything.md" needs
    # ".srcs/X.md.srcs/anything.md.srcs" to exist, meaning ".srcs/X.md.srcs/"
    # itself must become a directory -- the EXACT flat file "X.md"'s own
    # history file already occupies (or would occupy). With no auth in
    # this POC, any client could squat that name first to PERMANENTLY
    # block "X.md" from ever being created, since DELETE never removes
    # .srcs history (soft-delete/tombstone), so deleting the squatter
    # afterward would NOT have freed the directory it created. Fixed
    # preventively -- verified here end-to-end that the squat is rejected
    # up front and the real page is completely unaffected.
    squat = client.put("/pages/meeting-notes.md.srcs/x.md", json={"content": "squat"})
    assert squat.status_code == 400

    real = client.put("/pages/meeting-notes.md", json={"content": "hello"})
    assert real.status_code == 201
    assert client.get("/pages/meeting-notes.md").json()["content"] == "hello\n"


def test_health(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    # `status` stays the liveness answer and stays first; the snapshot keys are
    # a report, never a verdict -- see the endpoint's own docstring for why a
    # stale backup must not fail a health check.
    assert resp.json() == {
        "status": "ok",
        "snapshot": "absent",
        "snapshot_detail": "No vault snapshot configured.",
    }


def test_health_responds_to_head_not_just_get(client):
    # Regression test for a confirmed MEDIUM round-38 audit finding:
    # fastapi.routing.APIRoute -- unlike starlette.routing.Route, its own
    # base class -- does NOT auto-add HEAD support to a route declared
    # with GET. Every @app.get(...)/@router.get(...) in this app is sugar
    # for methods=["GET"], so without moziwiki.routing.HeadAsGetMiddleware
    # (see main.py's app.add_middleware(...)), EVERY GET route -- including
    # /health, the endpoint HEAD-based load-balancer/uptime-monitor health
    # checks specifically target to save bandwidth -- silently 405'd on a
    # HEAD request instead of RFC 7231 §4.3.2's GET-without-a-body
    # behavior, making this service look down to any such HEAD-based
    # check even while it was fully up.
    resp = client.head("/health")
    assert resp.status_code == 200
    assert resp.content == b""  # HEAD never has a body, even though GET's does
    # RFC 7231 §4.3.2: a HEAD response keeps the SAME headers a GET
    # response would have had, including Content-Length -- only the body
    # itself is omitted.
    assert resp.headers["content-length"] == client.get("/health").headers["content-length"]


def test_a_representative_set_of_get_routes_all_respond_to_head(client):
    # Companion to the test above: the fix is a single piece of ASGI
    # middleware (moziwiki/routing.py's HeadAsGetMiddleware, wired into
    # main.py's `app`) rather than anything per-router, so it covers every
    # route in the app uniformly -- verified here across one GET route
    # from each router, including error responses (a HEAD request that
    # would 400/404 as a GET must still 400/404, not 405).
    client.put("/pages/foo.md", json={"content": "hello\n"})
    for path in (
        "/health",  # main.py, declared directly on `app`
        "/pages",  # routers/pages.py
        "/pages/foo.md",
        "/recent-changes",  # routers/wiki.py
        "/wiki/foo.md",  # routers/views.py
        "/assets/missing.png",  # routers/assets.py -- 404 either way, still not 405
        "/tags/",  # routers/views.py -- a 400, not just a 200/404
    ):
        head_resp = client.head(path)
        get_resp = client.get(path)
        assert head_resp.status_code == get_resp.status_code, (
            f"{path}: HEAD={head_resp.status_code} but GET={get_resp.status_code}"
        )
        assert head_resp.status_code != 405, f"{path}: HEAD is not supported"
        assert head_resp.content == b""
        assert head_resp.headers.get("content-length") == get_resp.headers.get("content-length")


def test_head_does_not_mutate_state_the_way_the_real_verb_it_maps_to_would(client):
    # Regression guard: HeadAsGetMiddleware always maps HEAD to an internal
    # GET, never to any other method -- a HEAD request must never reach a
    # route registered for PUT/DELETE/etc. (there is no meaningful "HEAD
    # equivalent" of those, and RFC 7231 §4.3.2 defines HEAD purely in
    # terms of GET). Confirmed here by checking a HEAD to a page path
    # neither creates nor deletes anything.
    resp = client.head("/pages/brand-new-via-head.md")
    assert resp.status_code == 404  # not created as a side effect
    assert client.get("/pages/brand-new-via-head.md").status_code == 404


def test_head_support_does_not_change_the_generated_openapi_schema(client):
    # Regression guard for the SPECIFIC bug this fix's own first attempted
    # implementation introduced (found self-auditing this in round 38): a
    # custom `route_class` adding "HEAD" to each route's own `methods` set
    # fixed the HTTP-level behavior but made FastAPI's OpenAPI generator
    # emit a duplicate, spec-invalid `operationId` for every single route
    # (one "get" and one "head" schema entry sharing the same
    # auto-generated id, since FastAPI computes a route's `unique_id` ONCE
    # per route object, not per documented method) -- doing the HEAD
    # handling at the ASGI layer instead means the schema is untouched:
    # every path here must document ONLY the methods it always did, "head"
    # never appearing anywhere.
    schema = client.app.openapi()
    for path, path_item in schema["paths"].items():
        methods = {m for m in path_item if m in ("get", "put", "post", "delete", "patch", "options", "trace")}
        assert "head" not in path_item, f"{path}: HEAD leaked into the OpenAPI schema ({methods})"


# -- regression tests for the GPC-188 review findings ------------------------


def test_if_match_accepts_rfc_quoted_etag(client):
    """A spec-compliant client echoes the ETag header verbatim (quoted) as
    If-Match; that must work, not just the unquoted convention above."""
    client.put("/pages/hello.md", json={"content": "v1\n"})
    resp = client.put("/pages/hello.md", json={"content": "v2\n"}, headers={"If-Match": '"1.0"'})
    assert resp.status_code == 200


def test_recreate_page_after_delete_succeeds_with_if_none_match(client):
    """delete_page() is a soft delete (history keeps a tombstone commit), so
    recreating the page afterwards must be treated as a fresh create, not
    blocked as 'already exists' just because history is non-empty."""
    client.put("/pages/hello.md", json={"content": "v1\n"})
    client.delete("/pages/hello.md", headers={"If-Match": "*"})
    assert client.get("/pages/hello.md").status_code == 404

    resp = client.put("/pages/hello.md", json={"content": "reborn\n"}, headers={"If-None-Match": "*"})
    assert resp.status_code == 201
    assert resp.json()["content"] == "reborn\n"


def test_page_path_containing_versions_segment_is_readable(client):
    """A page literally nested under a 'versions' directory must not be
    hijacked by the GET .../versions/{version} route."""
    resp = client.put("/pages/docs/versions/1.0.md", json={"content": "real page content\n"})
    assert resp.status_code == 201

    resp = client.get("/pages/docs/versions/1.0.md")
    assert resp.status_code == 200
    assert resp.json()["content"] == "real page content\n"


def test_malformed_version_gets_a_clear_error_not_a_confusing_md_suffix_message(client):
    """Regression test for a confirmed MEDIUM round-36 audit finding: a
    version string that doesn't match SimpleRCS's own "N.N" format
    (VersionConvertor) never reaches the dedicated GET
    .../versions/{version:version} route at all -- Starlette simply
    doesn't match it and falls through to the generic GET /{path:path}
    (read_page) route, which treats the ENTIRE string as a page path and
    rejects it with a confusing "page paths must end with .md" message
    that has nothing to do with the client's actual mistake. A validly-
    formatted-but-nonexistent version (GET .../versions/9.9) correctly
    reaches the dedicated route and gets a clear 404 "Version '9.9' not
    found" -- this was the one class of "your version string is wrong"
    input that got an unrelated error instead."""
    client.put("/pages/foo.md", json={"content": "v1\n"})

    for malformed in ("1.2.3", "abc", "-1.0"):
        resp = client.get(f"/pages/foo.md/versions/{malformed}")
        assert resp.status_code == 400
        assert malformed in resp.json()["detail"]
        assert "not a valid version string" in resp.json()["detail"]

    # The sibling, already-correct case (valid format, nonexistent
    # version) must be completely unaffected.
    resp = client.get("/pages/foo.md/versions/9.9")
    assert resp.status_code == 404
    assert "not found" in resp.json()["detail"]


def test_malformed_version_does_not_hijack_a_real_nested_versions_page(client):
    """Regression guard for the fix above: a real page literally nested
    under a 'versions' directory (test_page_path_containing_versions_segment_is_readable
    above) must still read normally -- the clarified error message is
    only ever built AFTER storage.read_page() has already genuinely
    failed to find a page at the literal path, so it can never hijack
    this case."""
    resp = client.put("/pages/notes/versions/1.0.md", json={"content": "real nested page\n"})
    assert resp.status_code == 201
    resp = client.get("/pages/notes/versions/1.0.md")
    assert resp.status_code == 200
    assert resp.json()["content"] == "real nested page\n"


def test_page_path_containing_history_and_diff_segments_still_works(client):
    """Sanity check alongside the 'versions' case above: /history and /diff
    are safe by construction (a valid *.md page path can't end with either
    literal suffix), but worth pinning down explicitly."""
    for path in ("notes/history/log.md", "notes/diff/report.md"):
        assert client.put(f"/pages/{path}", json={"content": "x\n"}).status_code == 201
        assert client.get(f"/pages/{path}").status_code == 200


def test_page_path_collision_returns_400_not_500(client):
    """'foo.md' used first as a page, then as a directory prefix, must fail
    cleanly (bad input) rather than crash with an unhandled OSError."""
    assert client.put("/pages/foo.md", json={"content": "x"}).status_code == 201
    resp = client.put("/pages/foo.md/bar.md", json={"content": "y"})
    assert resp.status_code == 400
    # Regression test for a round-4 audit finding: this used to embed the
    # raw OSError text -- which includes the server's real absolute
    # filesystem path (WIKI_ROOT resolved) -- verbatim in the response body.
    # Every other 400 in this codebase only ever echoes back the
    # client-already-knows-it relative page path; the absolute on-disk
    # path (deployment layout / OS username / temp-dir naming) must never
    # appear in a client-facing response.
    detail = resp.json()["detail"]
    assert "/foo.md" not in detail  # no OS-resolved absolute path fragment
    assert "Errno" not in detail  # no raw OSError text at all


def test_control_character_in_path_rejected(client):
    resp = client.put("/pages/notes/evil%00.md", json={"content": "x"})
    assert resp.status_code == 400


def test_very_long_path_segment_rejected(client):
    resp = client.put(f"/pages/{'a' * 500}.md", json={"content": "x"})
    assert resp.status_code == 400


# -- OpenAPI schema accuracy (round-23 audit) -------------------------------


def test_openapi_422_schema_matches_the_actual_runtime_response_shape(client):
    """Regression test for a confirmed major round-23 audit finding:
    moziwiki/errors.py's RequestValidationError handler deliberately
    rewrites every 422 body to this API's usual `{"detail": "<string>"}`
    shape -- but FastAPI's automatic OpenAPI generation still declared the
    422 response for every parameterized route using its own default
    `HTTPValidationError` schema, which requires `detail` to be an ARRAY
    of `{loc, msg, type}` objects. The documented schema was actively
    WRONG (not just incomplete) for effectively this whole API's surface."""
    # Actual runtime shape: a plain string `detail`.
    resp = client.get("/pages/foo.md/history", params={"limit": 0})
    assert resp.status_code == 422
    assert isinstance(resp.json()["detail"], str)

    # The documented schema for that same 422 response must describe THAT
    # shape, not FastAPI's default array-of-ValidationError one.
    schema = client.app.openapi()
    error_detail_schema = schema["components"]["schemas"]["ErrorDetail"]
    assert error_detail_schema["properties"]["detail"]["type"] == "string"

    history_422 = schema["paths"]["/pages/{path}/history"]["get"]["responses"]["422"]
    assert history_422["content"]["application/json"]["schema"]["$ref"].endswith("/ErrorDetail")


def test_openapi_documents_412_for_put_and_delete(client):
    """Regression test for a confirmed minor round-23 audit finding:
    PUT/DELETE /pages/{path} are the two routes in this API built
    specifically around RFC 7232 conditional-request semantics
    (If-Match/If-None-Match) and routinely return 412 -- with a richer
    body (`expected_version`/`current_version`, fields no other response
    shape has) -- but neither route declared 412 anywhere in its OpenAPI
    `responses`, so a client/codegen consumer following the documented
    contract had no indication these endpoints can return the very
    precondition-failure response their headers exist to produce."""
    # Actual runtime behavior: PUT with a stale If-Match on a
    # never-created page does return 412 with the richer body.
    resp = client.put("/pages/nope-yet.md", json={"content": "a"}, headers={"If-Match": '"9.9"'})
    assert resp.status_code == 412
    assert "expected_version" in resp.json()
    assert "current_version" in resp.json()

    schema = client.app.openapi()
    assert "412" in schema["paths"]["/pages/{path}"]["put"]["responses"]
    assert "412" in schema["paths"]["/pages/{path}"]["delete"]["responses"]


def test_openapi_documents_the_x_wiki_author_length_cap(client):
    """Regression test for a confirmed minor round-28 audit finding:
    get_author() (moziwiki/dependencies.py) enforces its 200-character
    cap manually in the function body -- deliberately not via
    `Header(max_length=200)`, since that declarative constraint would run
    BEFORE the mojibake-recovery fix gets a chance to run (round 16) --
    but as a side effect, the generated OpenAPI schema for this header
    parameter lost every trace of the constraint entirely: no maxLength,
    no description, unlike PageWriteRequest.message's own documented
    maxLength: 2000. A client/codegen consumer following the spec had no
    way to learn the 200-character limit ahead of an otherwise-
    undocumented runtime 422."""
    # The cap is still very much enforced at runtime...
    resp = client.put("/pages/x.md", json={"content": "a"}, headers={"X-Wiki-Author": "a" * 201})
    assert resp.status_code == 422

    # ...and the schema must now say so, even though it can't express it
    # as a literal maxLength (see get_author()'s own docstring for why).
    schema = client.app.openapi()
    for method in ("put", "delete"):
        param = next(p for p in schema["paths"]["/pages/{path}"][method]["parameters"] if p["name"] == "x-wiki-author")
        description = param.get("description") or param["schema"].get("description", "")
        assert "200" in description, f"{method.upper()} /pages/{{path}}'s x-wiki-author lost its documented cap"


def test_openapi_documents_the_etag_response_header(client):
    """Regression test for a confirmed minor round-29 audit finding:
    read_page (GET) and write_page (PUT) both set response.headers["ETag"]
    imperatively on the injected Response object -- but neither route
    declared it via responses={code: {"headers": {...}}}, so FastAPI (which
    can only document headers set that way, never ones set at runtime)
    reported headers=None for every response entry on both routes, despite
    ETag/If-Match/If-None-Match being this API's own headline RFC 7232
    feature. A client/codegen consumer following only the generated spec
    had no way to discover an ETag is returned at all."""
    # The header is still very much set at runtime...
    get_resp = client.put("/pages/etag-test.md", json={"content": "hello\n"})
    assert "ETag" in get_resp.headers
    read_resp = client.get("/pages/etag-test.md")
    assert "ETag" in read_resp.headers
    # ...as does GET .../versions/{version} (round 43 -- see that route's
    # own docstring for why it used to be the one sibling missing this).
    version_resp = client.get("/pages/etag-test.md/versions/1.0")
    assert "ETag" in version_resp.headers

    # ...and the schema must now say so, for every status code that
    # actually carries it (GET's 200, PUT's 200-on-update and 201-on-create,
    # and .../versions/{version}'s own 200).
    schema = client.app.openapi()
    get_200 = schema["paths"]["/pages/{path}"]["get"]["responses"]["200"]
    assert "ETag" in (get_200.get("headers") or {})
    put_responses = schema["paths"]["/pages/{path}"]["put"]["responses"]
    assert "ETag" in (put_responses["200"].get("headers") or {})
    version_200 = schema["paths"]["/pages/{path}/versions/{version}"]["get"]["responses"]["200"]
    assert "ETag" in (version_200.get("headers") or {})
    assert "ETag" in (put_responses["201"].get("headers") or {})


def test_the_version_routes_etag_is_not_documented_as_the_live_pages_etag(client):
    """Regression test for a confirmed round-47 audit finding: round 43 gave
    GET /pages/{path}/versions/{version} its ETag by reusing the live routes'
    `_ETAG_RESPONSE_HEADER`, whose description -- published verbatim under
    this route in `app.openapi()` -- reads "This page's CURRENT version ...
    pass it back as `If-Match` on a subsequent PUT/DELETE for
    optimistic-concurrency control". The value this route emits is the
    REQUESTED historical version, so a client doing what the spec told it got
    a 412 for every version older than HEAD, which is the only case anyone
    fetches an old version in."""
    client.put("/pages/doc.md", json={"content": "v1\n"})
    client.put("/pages/doc.md", json={"content": "v2\n"}, headers={"If-Match": "*"})
    historical_etag = client.get("/pages/doc.md/versions/1.0").headers["etag"]

    # What the old description told a client to do, and what it gets.
    revert = client.put("/pages/doc.md", json={"content": "v1\n"}, headers={"If-Match": historical_etag})
    assert revert.status_code == 412, revert.text

    responses = client.app.openapi()["paths"]
    live = responses["/pages/{path}"]["get"]["responses"]["200"]["headers"]["ETag"]["description"]
    historical = responses["/pages/{path}/versions/{version}"]["get"]["responses"]["200"]["headers"]["ETag"][
        "description"
    ]
    assert historical != live, "the historical ETag must not be documented with the live routes' sentence"
    # It has to say which version it is, and that a conditional write needs
    # the other one -- the 412 above is the whole reason this text differs.
    assert "REQUESTED" in historical, historical
    assert "412" in historical, historical


def test_openapi_documents_if_match_and_if_none_match_request_headers(client):
    """Regression test for a confirmed low-severity round-32 audit
    finding: PUT/DELETE /pages/{path}'s `if_match`/`if_none_match`
    parameters were declared as bare `Header()` with no `description=` --
    unlike their response-side counterpart (`ETag`, round 29) and the
    sibling `X-Wiki-Author` header (round 28), both of which got
    deliberate descriptions for spec fidelity -- despite RFC 7232
    conditional requests being these two routes' own headline,
    most-heavily-commented feature. A codegen consumer following only the
    generated spec saw two undocumented, untyped optional string headers
    with no indication of what they mean or that a false precondition
    triggers the fully-documented 412 response sitting right next to
    them."""
    schema = client.app.openapi()
    put_params = {p["name"]: p for p in schema["paths"]["/pages/{path}"]["put"]["parameters"]}
    delete_params = {p["name"]: p for p in schema["paths"]["/pages/{path}"]["delete"]["parameters"]}

    assert put_params["if-match"].get("description")
    assert put_params["if-none-match"].get("description")
    assert delete_params["if-match"].get("description")


def test_openapi_only_points_if_match_at_methods_that_actually_return_an_etag(client):
    """Regression test for a confirmed low-severity round-49 audit finding:
    PUT /pages/{path}'s published `If-Match` description said the tag was
    "returned by a prior GET/PUT/DELETE on the same path". DELETE returns a
    bare 204 with NO headers at all (deliberately -- see `delete_page`), and
    its own `responses=` block correctly declares no ETag, so the same
    document told a client to fetch a value from the one method that emits
    none, and contradicted itself doing it. Same defect round 47 fixed for
    `/versions/{version}`'s ETag description one route over.

    Asserted against what the routes really emit, not against the wording:
    every method the description names must be one that actually sets the
    header."""
    client.put("/pages/doc.md", json={"content": "v1\n"})
    emitting = {
        "GET": client.get("/pages/doc.md").headers.get("etag"),
        "PUT": client.put("/pages/doc.md", json={"content": "v2\n"}, headers={"If-Match": "*"}).headers.get("etag"),
        "DELETE": client.delete("/pages/doc.md", headers={"If-Match": "*"}).headers.get("etag"),
    }
    assert emitting["GET"] and emitting["PUT"], emitting
    assert emitting["DELETE"] is None, "DELETE returns 204 with no headers -- see delete_page"

    schema = client.app.openapi()
    put_params = {p["name"]: p for p in schema["paths"]["/pages/{path}"]["put"]["parameters"]}
    description = put_params["if-match"]["description"]
    named = [method for method in emitting if method in description]
    assert named, description
    assert all(emitting[method] is not None for method in named), (
        f"the published If-Match description names {named}, but DELETE sets no ETag: {description}"
    )


def test_openapi_422_schema_correct_for_recent_changes_too(client):
    """Regression test for a confirmed minor round-24 audit finding:
    routers/wiki.py's APIRouter never got the same `responses={422:
    {"model": ErrorDetail}}` override routers/pages.py and
    routers/assets.py received in round 23 -- so GET /recent-changes
    (which has a real validated `limit` query parameter, same as
    /pages/{path}/history) still advertised FastAPI's default, wrong
    (array-shaped `detail`) 422 schema even though its actual runtime
    body is the same corrected `{"detail": <string>}` shape every other
    route in this API uses."""
    resp = client.get("/recent-changes", params={"limit": 0})
    assert resp.status_code == 422
    assert isinstance(resp.json()["detail"], str)

    schema = client.app.openapi()
    recent_changes_422 = schema["paths"]["/recent-changes"]["get"]["responses"]["422"]
    assert recent_changes_422["content"]["application/json"]["schema"]["$ref"].endswith("/ErrorDetail")


def test_write_page_reports_if_match_expected_version_when_both_headers_fail(client):
    """Regression test for a confirmed minor round-24 audit finding:
    write_page() evaluated If-None-Match BEFORE If-Match, the opposite of
    RFC 7232 §6's fixed precedence order. Whenever a client sent both
    headers and BOTH preconditions genuinely failed, the request still
    412'd either way, but the reported `expected_version` came from
    whichever precondition was checked first -- If-None-Match's failure
    always hardcodes `expected_version=None`, so the 412 body never
    surfaced the client's real If-Match value even though If-Match is the
    precondition RFC 7232 says must be evaluated (and therefore reported)
    first."""
    client.put("/pages/foo.md", json={"content": "hello"})
    client.put("/pages/foo.md", json={"content": "hello2"}, headers={"If-Match": '"1.0"'})  # -> version 1.1

    # Both preconditions are false: current version is 1.1 (not the
    # If-Match value 1.0), and If-None-Match's listed tag 1.1 DOES equal
    # the current version.
    resp = client.put(
        "/pages/foo.md",
        json={"content": "hello3"},
        headers={"If-Match": '"1.0"', "If-None-Match": '"1.1"'},
    )
    assert resp.status_code == 412
    assert resp.json()["expected_version"] == "1.0"  # the client's real If-Match value, not None


def test_write_page_succeeds_even_when_links_computation_hits_an_unrelated_storage_error(client, monkeypatch):
    """Regression test for a confirmed round-25 audit finding:
    _page_read()'s `links` field is computed via `storage.list_page_paths()`
    -- a wiki-wide scan that has nothing to do with the single page this
    write actually targets. Before this fix, an OSError anywhere else in
    the tree (a permission blip on a totally unrelated page, a transient
    failure on a synced subtree -- both explicitly treated as real,
    expected scenarios elsewhere in this codebase) raised StorageAccessError
    out of that scan and turned an ALREADY-DURABLY-COMMITTED write into a
    500 -- worse than a normal failed write, since the client has no way to
    tell "the write never happened" apart from "it happened but reporting
    it back blew up", and a client retrying per this API's own If-Match/
    If-None-Match semantics could get a spurious 412 or a duplicate commit.
    _page_read() now degrades `links` to `[]` on exactly this failure
    instead of failing the whole response."""

    def _raise(self):
        raise StorageAccessError("some/unrelated-page.md")

    monkeypatch.setattr(LocalFileStorage, "list_page_paths", _raise)

    resp = client.put("/pages/hello.md", json={"content": "hi [[world]]\n", "message": "initial"})
    assert resp.status_code == 201
    assert resp.json()["links"] == []

    # And the write really did durably commit -- not merely "returned 201
    # while silently discarding the content" -- confirmed via a plain GET
    # once list_page_paths() is no longer monkeypatched to fail.
    monkeypatch.undo()
    resp = client.get("/pages/hello.md")
    assert resp.status_code == 200
    assert resp.json()["content"] == "hi [[world]]\n"


def test_content_size_cap_is_measured_in_utf8_bytes_not_characters(client):
    """Regression test for a confirmed minor round-26 audit finding:
    PageWriteRequest.content's ~20MB cap used to be enforced via a bare
    Pydantic `Field(max_length=...)`, which counts Python string length
    (Unicode CODE POINTS), not UTF-8 byte size -- the actual quantity that
    determines in-memory footprint, which is what this cap's own docstring
    says it exists to bound. For 3-byte-per-character content (Korean, this
    deployment's real content per the futureworklab.co.kr domain -- see
    dependencies.py's get_author() for the identical, already-acknowledged
    concern), a 20,000,000-character body is ~60,000,000 real bytes and
    used to sail through the char-based cap untouched -- 3x the documented
    bound. Now measured directly via `len(content.encode("utf-8"))`."""
    # 7,000,000 Korean characters = 21,000,000 UTF-8 bytes -- comfortably
    # over the 20,000,000-byte cap despite being well under the OLD
    # 20,000,000-*character* cap that used to let this through.
    resp = client.put("/pages/korean.md", json={"content": "가" * 7_000_000})
    assert resp.status_code == 422
    assert isinstance(resp.json()["detail"], str)
    assert client.get("/pages/korean.md").status_code == 404  # never created


def test_content_size_cap_still_accepts_korean_content_under_the_byte_cap(client):
    """Regression guard for the fix above: legitimate, well-under-the-cap
    Korean content must not be penalized by the byte-based measurement --
    only content that genuinely exceeds the documented ~20MB bound."""
    resp = client.put("/pages/korean-ok.md", json={"content": "안녕하세요\n"})
    assert resp.status_code == 201


def test_page_links_field_ignores_wikilink_shaped_text_in_frontmatter(client):
    """Regression test for a confirmed major round-26 audit finding, HTTP
    layer: PageRead.links (built via _page_read() -> markup.extract_wikilinks())
    used to include a phantom link sourced purely from frontmatter property
    text, with no corresponding <a> anywhere in the actually-rendered page."""
    client.put(
        "/pages/source.md",
        json={"content": '---\nrelated: "[[target]]"\n---\nThis body has no real wikilink at all.\n'},
    )
    resp = client.get("/pages/source.md")
    assert resp.status_code == 200
    assert resp.json()["links"] == []


# -- regression tests for round-33 audit findings -------------------------


def test_if_none_match_repeated_as_separate_header_lines_still_matches_all_tags(client):
    """Regression test for a confirmed HIGH round-33 audit finding:
    `if_match`/`if_none_match` used to be declared as a scalar
    `Header()`, which FastAPI resolves via Starlette's `Headers.get()` --
    returning only the FIRST of multiple repeated header lines, silently
    dropping the rest. Repeating a comma-separable header across several
    lines is legal HTTP (RFC 7230 §3.2.2, semantically identical to one
    comma-joined line), and this module's own `_if_none_match_satisfied`
    already parses a comma-joined multi-tag list correctly -- but that
    support used to be bypassed whenever the same list arrived as
    separate repeated header FIELDS instead. Before this fix, sending the
    real current version as the SECOND of two `If-None-Match` lines
    silently overwrote the page instead of 412ing."""
    client.put("/pages/foo.md", json={"content": "hello"})
    client.put("/pages/foo.md", json={"content": "v2"}, headers={"If-Match": '"1.0"'})  # -> version 1.1

    resp = client.put(
        "/pages/foo.md",
        json={"content": "raw-overwrite"},
        headers=[("If-None-Match", '"bogus-first"'), ("If-None-Match", '"1.1"')],
    )
    assert resp.status_code == 412
    assert client.get("/pages/foo.md").json()["content"] == "v2\n"


def test_if_match_repeated_as_separate_header_lines_matches_any_listed_tag(client):
    """Regression guard for the fix above, opposite direction: a real
    matching entity-tag sent as the SECOND of two separate `If-Match`
    header lines must still satisfy the precondition -- not silently
    ignored the way the finding's own repro demonstrated."""
    client.put("/pages/bar.md", json={"content": "hello"})  # -> version 1.0

    resp = client.put(
        "/pages/bar.md",
        json={"content": "updated via multi-line if-match"},
        headers=[("If-Match", '"0.9"'), ("If-Match", '"1.0"')],
    )
    assert resp.status_code == 200
    assert client.get("/pages/bar.md").json()["content"] == "updated via multi-line if-match\n"


def test_delete_if_match_repeated_as_separate_header_lines_matches_any_listed_tag(client):
    """Regression guard for DELETE's own if_match parameter, which got
    the identical fix."""
    client.put("/pages/baz.md", json={"content": "hello"})  # -> version 1.0

    resp = client.delete("/pages/baz.md", headers=[("If-Match", '"0.9"'), ("If-Match", '"1.0"')])
    assert resp.status_code == 204
    assert client.get("/pages/baz.md").status_code == 404


def test_preview_documents_its_error_bodies_as_json_because_that_is_what_it_sends(client):
    """Regression test for a confirmed round-49 audit finding: `GET
    /assets/{path}/preview` carries `response_class=HTMLResponse` (right for
    the 200, which really is an HTML fragment), and FastAPI applies a route's
    response-class media type to EVERY response it builds from a `model` --
    so the 404 and the router-level 422 published `ErrorDetail` under a
    `text/html` content key while the handler answers `application/json`. A
    client generated from that spec has no JSON decoder registered for the
    status it actually receives, which is the same class of gap `ErrorDetail`
    exists to close (see its docstring in schemas.py).

    Checks the spec against the RUNTIME response rather than against a
    hard-coded media type, and checks the 200 too, so "fixed" cannot mean the
    fragment stopped being documented as HTML."""
    live = client.get("/assets/attachments/nope.xlsx/preview")
    assert live.status_code == 404
    assert live.headers["content-type"].split(";")[0] == "application/json"
    assert isinstance(live.json()["detail"], str)

    schema = client.app.openapi()
    responses = schema["paths"]["/assets/{path}/preview"]["get"]["responses"]
    assert set(responses["200"]["content"]) == {"text/html"}
    for status in ("404", "422"):
        assert set(responses[status]["content"]) == {"application/json"}, responses[status]
        ref = responses[status]["content"]["application/json"]["schema"]["$ref"]
        assert ref.rsplit("/", 1)[-1] in schema["components"]["schemas"], ref


def test_asset_if_none_match_repeated_as_separate_header_lines_still_matches_all_tags(client, tmp_path):
    """Regression test for a confirmed low-severity round-49 audit finding,
    and the third member of the family above: `routers/assets.py`'s
    conditional GET read its precondition with `request.headers.get(...)`,
    so it saw only the FIRST `If-None-Match` line -- the exact gap
    `_join_repeated_header` closed for `/pages` in round 33, left open on
    the read side. Lives beside its `/pages` siblings deliberately: the two
    routers implement this comparison separately (see
    `_if_none_match_matches`'s own docstring for why), so the guard that
    stops one from drifting past the other has to name both.

    Milder than the write-side version -- a missed 304, not a bypassed
    precondition -- but `/assets` sends `Cache-Control: no-cache`, so every
    reuse revalidates and the miss is paid on every request.

    Both spellings are asserted, so "fixed" cannot mean the one-line form
    quietly stopped working."""
    (tmp_path / "wiki" / "attachments").mkdir(parents=True, exist_ok=True)
    (tmp_path / "wiki" / "attachments" / "diagram.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 40)

    etag = client.get("/assets/attachments/diagram.png").headers["etag"]

    one_line = client.get("/assets/attachments/diagram.png", headers={"If-None-Match": f'"stale", {etag}'})
    assert one_line.status_code == 304

    two_lines = client.get(
        "/assets/attachments/diagram.png",
        headers=[("If-None-Match", '"stale"'), ("If-None-Match", etag)],
    )
    assert two_lines.status_code == 304
    assert two_lines.content == b""


def test_put_with_unchanged_content_returns_200_and_the_same_etag(client):
    """A PUT that changes nothing commits no version, and its ETag stays the
    one the caller already held -- the property a read-modify-write client
    depends on: it can keep using the ETag it has as its next If-Match
    instead of having to re-GET after every write it turned out not to
    make. See LocalFileStorage.write_page's no-op guard."""
    created = client.put("/pages/hello.md", json={"content": "same\n", "message": "initial"})
    assert created.status_code == 201

    again = client.put("/pages/hello.md", json={"content": "same\n", "message": "no change"}, headers={"If-Match": "*"})

    assert again.status_code == 200
    assert again.headers["etag"] == created.headers["etag"] == '"1.0"'
    assert again.json()["version"] == "1.0"
    # The real edit's message survives -- the no-op reports the version that
    # IS current, it doesn't restamp it with the caller's metadata.
    assert again.json()["message"] == "initial"
    assert [entry["version"] for entry in client.get("/pages/hello.md/history").json()] == ["1.0"]


def test_put_with_unchanged_content_still_honours_if_match(client):
    """The no-op guard runs after the precondition gate, so a stale If-Match
    is still a 412 even when there would have been nothing to write."""
    client.put("/pages/hello.md", json={"content": "v1\n"})
    client.put("/pages/hello.md", json={"content": "v2\n"}, headers={"If-Match": "*"})

    resp = client.put("/pages/hello.md", json={"content": "v2\n"}, headers={"If-Match": '"1.0"'})

    assert resp.status_code == 412


# --- 428: unconditional writes that would destroy something --------------
#
# The guarantee the MCP surface always had, moved down to where it holds for
# every client rather than only for the one that opted into MCP.


def test_creating_a_new_page_needs_no_precondition(client):
    """The rule is about DESTROYING content, not about writing. Nothing can
    be lost on a path that doesn't exist yet, and requiring a precondition
    there would break bulk import for a conflict that cannot happen."""
    resp = client.put("/pages/brand-new.md", json={"content": "hello\n"})

    assert resp.status_code == 201


def test_unconditional_overwrite_of_an_existing_page_is_428(client):
    client.put("/pages/hello.md", json={"content": "original\n"})

    resp = client.put("/pages/hello.md", json={"content": "clobbered\n"})

    assert resp.status_code == 428
    assert client.get("/pages/hello.md").json()["content"] == "original\n"
    assert client.get("/pages/hello.md").json()["version"] == "1.0"


def test_428_says_what_to_send_instead(client):
    """A 428 that doesn't name the fix is just a wall. RFC 6585 §3 exists so
    the client can retry conditionally -- the body has to say so."""
    client.put("/pages/hello.md", json={"content": "v1\n"})

    detail = client.put("/pages/hello.md", json={"content": "v2\n"}).json()["detail"]

    assert "If-Match" in detail
    assert "If-None-Match" in detail


def test_428_is_not_412(client):
    """Different situations, deliberately different codes: 412 is "you told
    me which version you expected and you were wrong"; 428 is "you didn't
    say". Collapsing them would tell a client to re-read and retry when the
    real fix is to send a header at all."""
    client.put("/pages/hello.md", json={"content": "v1\n"})

    assert client.put("/pages/hello.md", json={"content": "v2\n"}).status_code == 428
    assert client.put("/pages/hello.md", json={"content": "v2\n"}, headers={"If-Match": '"9.9"'}).status_code == 412


@pytest.mark.parametrize("header", ["If-Match", "If-None-Match"])
def test_either_precondition_satisfies_the_requirement(client, header):
    """It asks for a precondition, not for a specific one -- `If-None-Match`
    is the create-only client's honest statement of intent, and it fails
    loudly (412) rather than clobbering, which is all this rule wants."""
    client.put("/pages/hello.md", json={"content": "v1\n"})

    resp = client.put("/pages/hello.md", json={"content": "v2\n"}, headers={header: "*"})

    assert resp.status_code in (200, 412)  # satisfied, or honestly refused -- never 428


def test_the_requirement_can_be_turned_off_for_bulk_import(permissive_client):
    """Blind upsert is the point of an importer, and there is no concurrent
    editor to lose -- this wiki's own linkBrain importer is exactly that
    shape. It is a deliberate, temporary act, which is why it's a setting
    rather than something a client decides per-request by omitting a header."""
    permissive_client.put("/pages/hello.md", json={"content": "v1\n"})

    resp = permissive_client.put("/pages/hello.md", json={"content": "v2\n"})

    assert resp.status_code == 200
    assert permissive_client.get("/pages/hello.md").json()["content"] == "v2\n"


def test_the_browser_editor_already_satisfies_the_requirement(client):
    """Not a claim about the JS -- an assertion that the exact headers
    `templates/js/edit_save.js` sends are accepted. The editor has sent
    these since round 31, which is why turning this on by default costs
    this deployment nothing."""
    created = client.put("/pages/hello.md", json={"content": "v1\n"}, headers={"If-None-Match": "*"})
    assert created.status_code == 201

    updated = client.put(
        "/pages/hello.md",
        json={"content": "v2\n"},
        headers={"If-Match": created.headers["etag"]},
    )

    assert updated.status_code == 200


def test_openapi_documents_409_for_put_and_all_three_of_moves_own_cases(client, monkeypatch, tmp_path: Path):
    """Regression test for a round-47 second-pass finding: the
    composition-twin gate added a brand-new 409 to this API and put it in
    neither route's OpenAPI `responses`.

    Two distinct gaps. On PUT the status had no entry AT ALL, so a
    client/codegen consumer following the generated spec had no indication
    this route can 409 -- and this one is easy to mis-handle, because it is
    the one conflict on a route whose whole vocabulary is If-Match/
    If-None-Match and that NO precondition value can resolve: the collision
    is with a different path, so "retry with a fresh ETag" loops forever. On
    the move route 409 was declared, but its description enumerated the two
    ways a destination could be taken, and there are now three (the third
    raising a different exception type).

    The runtime half is asserted first, and through the real gate: a
    description that documents an unreachable status is the same
    guard-that-does-not-guard this round has been closing. The twin is
    supplied through the `_directory_entry_names()` seam because macOS/APFS
    folds Unicode composition -- see `tests/test_local_storage.py`'s
    composition-twin section header for the full argument."""
    import unicodedata

    from moziwiki.storage import local as local_storage

    root = tmp_path / "wiki"
    root.mkdir(parents=True, exist_ok=True)
    on_disk = unicodedata.normalize("NFD", "회의.md")
    asked = unicodedata.normalize("NFC", "회의.md")
    real = local_storage._directory_entry_names
    monkeypatch.setattr(
        local_storage,
        "_directory_entry_names",
        lambda directory: [*real(directory), on_disk] if directory == root else real(directory),
    )

    put = client.put(f"/pages/{asked}", json={"content": "meeting\n"})
    assert put.status_code == 409
    assert isinstance(put.json()["detail"], str)
    # Not 412: no precondition value makes this write succeed.
    retried = client.put(f"/pages/{asked}", json={"content": "meeting\n"}, headers={"If-None-Match": "*"})
    assert retried.status_code == 409

    client.put("/pages/Draft.md", json={"content": "d\n"})
    moved = client.post("/pages/Draft.md/move", json={"to": asked})
    assert moved.status_code == 409

    schema = client.app.openapi()
    put_responses = schema["paths"]["/pages/{path}"]["put"]["responses"]
    assert "409" in put_responses, "PUT really returns 409 and the published contract has to say so"
    assert "Unicode composition" in put_responses["409"]["description"]
    move_409 = schema["paths"]["/pages/{path}/move"]["post"]["responses"]["409"]["description"]
    assert "Unicode composition" in move_409, "the third way a destination can be unavailable"
    assert "THREE" in move_409, "the enumeration has to say how many cases it is enumerating"


# -- round 52 ---------------------------------------------------------------


def test_every_status_this_router_really_answers_is_in_the_published_spec(client) -> None:
    """Regression test for a confirmed round-52 audit finding, and the guard
    the finding's root cause needed.

    `DELETE /pages/{path}` on a page that does not exist raises
    `PageNotFoundError` and answers 404, and its `responses=` block declared
    400/412/428 only -- so `app.openapi()` reported
    `['204','400','412','422','428']` for DELETE against its sibling GET's
    `['200','400','404','422']`. A client generated from the spec
    (openapi-generator, orval) builds its typed union from `responses` alone,
    so the 404 arrives as an unmodelled status rather than as the "already
    gone" branch every other route here models.

    The one-line fix is not the interesting half. Round 50's own module
    comment claimed it "drove every route/method pair on this router and
    diffed the real status against the published spec", and it had missed
    this -- because nothing pinned the result, so the claim was a note about
    something that happened once. This drives a table of REAL requests
    through the router and fails on any status it observes that the spec does
    not declare. It cannot prove exhaustiveness -- no test drives a status
    nobody thought to provoke -- but it re-runs, which the prose did not.

    Fails rather than hangs without the fix: the DELETE-on-missing row
    observes 404 and the spec lookup does not contain it."""
    client.put("/pages/P.md", json={"content": "body\n"}, headers={"If-None-Match": "*"})
    client.put("/pages/Occupied.md", json={"content": "x\n"}, headers={"If-None-Match": "*"})
    etag = client.get("/pages/P.md").headers["ETag"]

    # (method, url, template, kwargs) -- `template` is the OpenAPI path this
    # request routes to, since that is the key the spec is filed under.
    cases = [
        ("GET", "/pages", "/pages", {}),
        ("GET", "/pages/P.md", "/pages/{path}", {}),
        ("GET", "/pages/nope.md", "/pages/{path}", {}),
        ("GET", "/pages/nosuffix", "/pages/{path}", {}),
        ("GET", "/pages/P.md/history", "/pages/{path}/history", {}),
        ("GET", "/pages/nope.md/history", "/pages/{path}/history", {}),
        ("GET", "/pages/nosuffix/history", "/pages/{path}/history", {}),
        ("GET", "/pages/P.md/versions/1.0", "/pages/{path}/versions/{version}", {}),
        ("GET", "/pages/P.md/versions/9.9", "/pages/{path}/versions/{version}", {}),
        ("GET", "/pages/nosuffix/versions/1.0", "/pages/{path}/versions/{version}", {}),
        ("GET", "/pages/P.md/diff?a=1.0&b=1.0", "/pages/{path}/diff", {}),
        ("GET", "/pages/nope.md/diff?a=1.0&b=1.0", "/pages/{path}/diff", {}),
        ("GET", "/pages/P.md/diff", "/pages/{path}/diff", {}),
        ("GET", "/pages/P.md/backlinks", "/pages/{path}/backlinks", {}),
        ("GET", "/pages/nosuffix/backlinks", "/pages/{path}/backlinks", {}),
        ("PUT", "/pages/Fresh.md", "/pages/{path}", {"json": {"content": "n\n"}}),
        ("PUT", "/pages/P.md", "/pages/{path}", {"json": {"content": "n\n"}}),
        ("PUT", "/pages/P.md", "/pages/{path}", {"json": {"content": "n\n"}, "headers": {"If-Match": '"9.9"'}}),
        ("PUT", "/pages/P.md", "/pages/{path}", {"json": {"content": "n\n"}, "headers": {"If-Match": etag}}),
        ("PUT", "/pages/nosuffix", "/pages/{path}", {"json": {"content": "n\n"}}),
        ("PUT", "/pages/P.md", "/pages/{path}", {"json": {}}),
        ("POST", "/pages/nope.md/move", "/pages/{path}/move", {"json": {"to": "Q.md"}}),
        ("POST", "/pages/P.md/move", "/pages/{path}/move", {"json": {"to": "Occupied.md"}}),
        (
            "POST",
            "/pages/P.md/move",
            "/pages/{path}/move",
            {"json": {"to": "Q.md"}, "headers": {"If-Match": '"9.9"'}},
        ),
        ("POST", "/pages/P.md/move", "/pages/{path}/move", {"json": {"to": "../escape.md"}}),
        ("POST", "/pages/P.md/move", "/pages/{path}/move", {"json": {}}),
        ("POST", "/pages/P.md/move", "/pages/{path}/move", {"json": {"to": "Q.md"}}),
        ("DELETE", "/pages/nope.md", "/pages/{path}", {}),
        ("DELETE", "/pages/Occupied.md", "/pages/{path}", {}),
        ("DELETE", "/pages/Occupied.md", "/pages/{path}", {"headers": {"If-Match": '"9.9"'}}),
        ("DELETE", "/pages/nosuffix", "/pages/{path}", {}),
        ("DELETE", "/pages/Occupied.md", "/pages/{path}", {"headers": {"If-Match": '"1.0"'}}),
    ]

    spec = client.app.openapi()
    observed: dict[tuple[str, str], set[str]] = {}
    undeclared = []
    for method, url, template, kwargs in cases:
        status = str(client.request(method, url, **kwargs).status_code)
        observed.setdefault((method, template), set()).add(status)
        declared = spec["paths"][template][method.lower()]["responses"]
        if status not in declared:
            undeclared.append((method, url, status, sorted(declared)))

    assert not undeclared, f"statuses this router really answers that the spec does not declare: {undeclared}"

    # The table has to actually reach the shapes the finding is about, or it
    # would pass by driving nothing. Absolute statuses, not derived ones.
    assert "404" in observed[("DELETE", "/pages/{path}")], "the DELETE-on-a-missing-page row must really 404"
    assert {"200", "201", "400", "412", "422", "428"} <= observed[("PUT", "/pages/{path}")]
    assert {"200", "400", "404", "409", "412", "422"} <= observed[("POST", "/pages/{path}/move")]


def test_a_delete_refused_by_the_live_file_guard_is_a_409_the_spec_declares(client, monkeypatch) -> None:
    """`LiveFileChangedError` reaches the client from DELETE as well as from
    PUT, and round 52's `errors.py` row makes both a 409 instead of a 500.

    DELETE's `responses=` block had no 409 at all before that, so this pins
    both halves at once: the real status, and the published contract that has
    to declare it. Raised from `delete_page` rather than raced for, because
    the timing of the real collision is exactly what the storage layer's own
    tests own; what this file owns is what the HTTP surface does with it."""
    from moziwiki.storage import local as local_storage
    from moziwiki.storage.exceptions import LiveFileChangedError

    client.put("/pages/P.md", json={"content": "body\n"}, headers={"If-None-Match": "*"})

    def refuse(self, path, **kwargs):
        raise LiveFileChangedError(path, "another program saved this page while your delete was being written")

    monkeypatch.setattr(local_storage.LocalFileStorage, "delete_page", refuse)

    response = client.delete("/pages/P.md", headers={"If-Match": '"1.0"'})

    assert response.status_code == 409
    assert "changed on disk mid-operation" in response.json()["detail"]

    declared = client.app.openapi()["paths"]["/pages/{path}"]["delete"]["responses"]
    assert "409" in declared, "DELETE really returns 409 and the published contract has to say so"
    assert "404" in declared, "and 404, which it has always really returned"


def test_deleting_an_externally_removed_page_over_http_needs_no_precondition(client, tmp_path: Path):
    """The whole round-56 loop across the real HTTP surface, on the DEFAULT
    fixture -- `require_write_preconditions=True`, which is what this
    deployment runs.

    `GET /external-changes` hands the caller a `version`, and the instinct is
    to echo it back as `If-Match`. That is 412, and so is `"*"`: RFC 7232 §3.1
    reads `"*"` as "the resource currently has some representation", and this
    one has none. The bare DELETE is the shape that works, and 428 does not
    fire for it -- a delete that discards nothing unread is not asked for a
    precondition it could not have satisfied anyway.

    The 412's body is the self-contradictory-looking one the route's own
    OpenAPI description now warns about, and pinning it here is what keeps
    that warning honest."""
    client.put(
        "/pages/notes/alpha.md",
        json={"content": "alpha\n", "message": "first"},
        headers={"If-None-Match": "*"},
    )
    (tmp_path / "wiki" / "notes" / "alpha.md").unlink()  # removed in Obsidian

    reported = client.get("/external-changes").json()
    assert [(c["path"], c["verdict"]) for c in reported["changes"]] == [("notes/alpha.md", "deleted")]
    reported_version = reported["changes"][0]["version"]

    echoing_the_report = client.delete("/pages/notes/alpha.md", headers={"If-Match": f'"{reported_version}"'})
    assert echoing_the_report.status_code == 412, "no If-Match can be satisfied without a live representation"
    body = echoing_the_report.json()
    assert body["expected_version"] == body["current_version"] == reported_version, (
        "the 412 echoes the same version on both sides -- documented on the route, because it "
        "reads like a bug and is not one"
    )
    assert client.delete("/pages/notes/alpha.md", headers={"If-Match": "*"}).status_code == 412
    assert client.delete("/pages/notes/alpha.md", headers={"If-Match": '"*"'}).status_code == 412

    cleared = client.delete("/pages/notes/alpha.md")
    assert cleared.status_code == 204, (
        f"the bare DELETE is the documented fix and must not be a 428 either; got {cleared.status_code} {cleared.text}"
    )

    history = client.get("/pages/notes/alpha.md/history").json()
    assert [e["message"] for e in history] == ["[deleted]", "first"], (
        "a real tombstone on top of the page's real past -- not a replacement for it"
    )
    assert client.get("/pages/notes/alpha.md").status_code == 404
    assert client.get("/external-changes").json()["changes"] == [], "the report is clear"

    # And it does not become a way to delete the same history twice.
    assert client.delete("/pages/notes/alpha.md").status_code == 404
