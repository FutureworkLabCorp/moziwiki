"""Pydantic request/response models for the `/pages` API."""

from pydantic import BaseModel, Field, field_validator

from moziwiki.config import _is_unsafe_control_or_bidi_codepoint
from moziwiki.storage.base import AmbiguousTargetKind, ExternalChangeVerdict


def _has_dangerous_control_character(value: str) -> bool:
    """True if `value` contains a character `_is_unsafe_control_or_bidi_codepoint()`
    (config.py) flags OTHER than `\\n`/`\\r`/`\\t` -- a deliberately
    NARROWER check than `moziwiki.config._has_control_character()` (which
    `Settings` applies to `root`/`history_dirname`, and
    `dependencies.get_author()` applies to the `X-Wiki-Author` header):
    those two are short, single-line identifiers with no legitimate
    reason to contain ANY control character, but `content`/`message`
    below are genuinely multi-line free text (markdown page bodies;
    commit messages that can reasonably span more than one line) --
    rejecting `\\n` itself would break ordinary, legitimate use rather
    than fix anything. `\\t` is allowed for the same "ordinary content
    shape" reason (markdown indentation). `\\r` is allowed for the same
    reason again -- see the round-43 addition below for why it was
    missing until now.

    Found auditing this in round 41: `content`/`message` get committed
    into the exact same `.srcs` history entry (`rcs.commit(content,
    author=author, log=message)`, storage/local.py's write_page()) that
    `author` does, and the underlying SimpleRCS codec only ever escapes
    the block-quoting `@` character -- nothing about control bytes --
    but until this fix, NEITHER field's validator checked for anything
    beyond UTF-8 byte length (`_content_must_not_exceed_byte_cap`/
    `_message_must_not_exceed_byte_cap` below). An unauthenticated client
    (no auth exists in this POC) could embed a raw ANSI/C0 terminal
    escape sequence (ESC 0x1B and friends) in either field via a
    completely ordinary JSON body (`"\\u001b..."` is valid, unremarkable
    JSON, no header-grammar trick needed the way `author`'s HTTP-header
    delivery path requires) -- durably persisted into `.srcs` forever (no
    "amend a past commit" operation exists) and reachable by any admin
    who directly inspects that file (`storage/local.py`'s own module
    docstring repeatedly frames `.srcs` as "friendly to being opened
    directly in an editor") or any CLI client that renders this API's
    JSON `content`/`message` fields in a terminal.

    Widened in round 42 to import, and reuse, `config.py`'s shared
    `_is_unsafe_control_or_bidi_codepoint()` predicate instead of this
    module's own independent `(ord(ch) < 0x20 and ...) or ord(ch) == 0x7F`
    copy -- that duplication is exactly why this check (and the two
    OTHER, separately-duplicated copies `config._has_control_character()`/
    `storage/local.py`'s own former inline check had) stayed narrower than
    it should have been: Unicode NEL/LINE SEPARATOR/PARAGRAPH SEPARATOR
    (U+0085/U+2028/U+2029) and bidi-override/isolate control characters
    (U+202A-U+202E, U+2066-U+2069 -- see `config.py`'s own
    `_BIDI_CONTROL_CODEPOINTS`/`_UNICODE_LINE_BREAK_CODEPOINTS` docstrings
    for the full reasoning on each, including the "Trojan Source"/
    CVE-2021-42574 filename/text-spoofing angle) all sailed through
    unfiltered into `content`/`message` -- durably committed into `.srcs`
    history and echoed back verbatim in every `PageRead` JSON response --
    exactly like the page-path and author gaps round 42 also fixed.

    Round 47 note, because "accepted" is easy to over-read here: `\\r` is
    accepted at THIS layer and is not stored as `\\r`. `LocalFileStorage`
    folds it to `\\n` on the way into SimpleRCS (see `_without_cr`'s own
    docstring -- the reverse-delta format cannot represent a `\\r` and
    silently reconstructs another version's content for pages that have
    one), and `write_page()` writes the `.md` file from HEAD read back,
    so the vault is LF-canonical. Nothing about the rule below changes:
    the 422 this fix removed stays removed, which is the whole of what
    round 43 decided.

    `\\r` (0x0D) added to the allow-list in round 43: this check's own
    `\\n`/`\\t` exceptions were carved out specifically because `content`/
    `message` are "genuinely multi-line free text" where those two
    characters are ordinary, not dangerous -- but `\\r` (Windows-style
    CRLF line endings) is EQUALLY ordinary for the same reason, and had
    no comment anywhere explaining its omission, an oversight rather than
    a deliberate decision. Before this fix, any content/message
    containing a bare `\\r` -- Windows Notepad, many Windows markdown
    editors, browsers/tools with `core.autocrlf`-style normalization,
    copy-paste from a Windows app, all completely ordinary non-malicious
    authoring workflows -- was unconditionally rejected with a 422 whose
    own message ("must not contain control characters (other than
    newlines/tabs)") is actively misleading about which specific
    character is the problem (a client reasonably reads "newlines" as
    covering the CRLF convention they used). This also directly
    contradicted `markup.py`'s own `_FRONTMATTER_RE = re.compile(r"\\A---
    \\r?\\n(?P<yaml>.*?)\\r?\\n(?:---|\\.\\.\\.)[ \\t]*\\r?\\n?", re.DOTALL)`,
    which explicitly anticipates and matches `\\r?\\n` -- that renderer
    code was written assuming CRLF-delimited frontmatter is a legitimate,
    reachable input shape, but with this schema-level rejection in place
    it could never actually be reached via the public write API at all.
    """
    return any(_is_unsafe_control_or_bidi_codepoint(ch) and ch not in ("\n", "\r", "\t") for ch in value)


class PageSummary(BaseModel):
    """One row of the `GET /pages` listing, or of `GET /recent-changes`
    (same shape — recent-changes is just this sorted by date, see
    docs/SPEC.md §4.3)."""

    path: str
    version: str
    author: str
    date: str
    message: str = ""


class PageRead(BaseModel):
    path: str
    content: str
    version: str
    author: str
    date: str
    message: str = ""
    links: list[str] = Field(
        default_factory=list,
        description="Page paths this page's content links to via [[wikilinks]] (unresolved targets omitted).",
    )


#: Placeholder POC-scope cap (~20MB) so a single PUT can't force the server
#: to buffer an unbounded body in memory before anything gets to reject it.
#: A real deployment likely also wants an ASGI/reverse-proxy-level body-size
#: limit in front of this (Pydantic only sees the body after Starlette has
#: already read and decoded it), which is out of scope here.
#:
#: Measured in UTF-8 BYTES, not Python string length -- found auditing this
#: in round 26: this used to be enforced via a bare `Field(max_length=...)`,
#: but Pydantic's `max_length` on a `str` field counts Unicode CODE POINTS,
#: not the UTF-8 byte size that actually determines in-memory footprint (the
#: same docstring here even already acknowledged Pydantic only sees the body
#: "after Starlette has already read and decoded it"). For 1-byte-per-char
#: ASCII content the two are equivalent, but for this deployment's real
#: content -- a Korean team, per the futureworklab.co.kr domain, the same
#: real (not hypothetical) concern `dependencies.py`'s `get_author()` and
#: `storage/local.py`'s `_MAX_SEGMENT_BYTES` check are both already built
#: around -- every character costs 3 bytes in UTF-8: a 20,000,000-character
#: Korean-text PUT body is ~60,000,000 actual bytes, 3x this cap's own
#: documented bound, and used to sail through `max_length` untouched.
#: Enforced via `_content_must_not_exceed_byte_cap` below instead, which
#: measures `len(content.encode("utf-8"))` directly.
#:
#: `content`'s own `Field(...)` never got a `description=` documenting this
#: cap the way the sibling `message` field did in round 31 -- found
#: auditing this in round 32: `app.openapi()` showed `message` with a full
#: description of its byte cap, while `content` was a bare, undocumented
#: `{"type": "string", "title": "Content"}`, leaving a codegen consumer
#: with no way to discover the ~20MB limit from the spec itself (the exact
#: gap `get_author()`'s `X-Wiki-Author` header docstring already describes
#: fixing the same way, round 28). Added below, mirroring `message`'s own.
_MAX_CONTENT_BYTES = 20_000_000

#: Same UTF-8-bytes-not-code-points reasoning as `_MAX_CONTENT_BYTES` above,
#: found auditing this in round 31: this field used to be enforced via a
#: bare `Field(max_length=2000)`, which -- exactly like the pre-round-26
#: `content` field -- counts Unicode CODE POINTS, not UTF-8 bytes. For this
#: deployment's real (Korean) commit messages every character costs 3
#: bytes, so a 2000-character Korean `message` is ~6000 actual bytes, 3x
#: what the "2000" in the cap implies, and used to sail through
#: `max_length` untouched (confirmed reproducible:
#: `PageWriteRequest(content="x", message="김" * 2000)` used to succeed).
#: Enforced via `_message_must_not_exceed_byte_cap` below instead, which
#: measures `len(message.encode("utf-8"))` directly -- same pattern as
#: `_content_must_not_exceed_byte_cap`.
_MAX_MESSAGE_BYTES = 2000


class PageWriteRequest(BaseModel):
    content: str = Field(
        description=(
            f"The page's full new content (markdown). Capped at {_MAX_CONTENT_BYTES} UTF-8 bytes. "
            "Must not contain control characters other than newlines/carriage returns/tabs."
        ),
    )
    message: str = Field(
        default="",
        description=(
            f"Optional commit message describing the edit. Capped at {_MAX_MESSAGE_BYTES} UTF-8 bytes. "
            "Must not contain control characters other than newlines/carriage returns/tabs."
        ),
    )

    @field_validator("content")
    @classmethod
    def _content_must_not_exceed_byte_cap(cls, value: str) -> str:
        size = len(value.encode("utf-8"))
        if size > _MAX_CONTENT_BYTES:
            raise ValueError(
                f"content is too large ({size} UTF-8 bytes) -- the cap is {_MAX_CONTENT_BYTES} bytes",
            )
        return value

    @field_validator("content")
    @classmethod
    def _content_must_not_contain_dangerous_control_characters(cls, value: str) -> str:
        # See `_has_dangerous_control_character()`'s own docstring (round
        # 41, widened in round 43) for the full reasoning -- `\n`/`\r`/`\t`
        # are allowed (ordinary markdown, including Windows-style CRLF),
        # everything else in the control-character range isn't.
        if _has_dangerous_control_character(value):
            raise ValueError("content must not contain control characters (other than newlines/carriage returns/tabs)")
        return value

    @field_validator("message")
    @classmethod
    def _message_must_not_exceed_byte_cap(cls, value: str) -> str:
        size = len(value.encode("utf-8"))
        if size > _MAX_MESSAGE_BYTES:
            raise ValueError(
                f"message is too large ({size} UTF-8 bytes) -- the cap is {_MAX_MESSAGE_BYTES} bytes",
            )
        return value

    @field_validator("message")
    @classmethod
    def _message_must_not_contain_dangerous_control_characters(cls, value: str) -> str:
        # Same reasoning and exact check as `content`'s identical
        # validator above -- see `_has_dangerous_control_character()`'s
        # own docstring.
        if _has_dangerous_control_character(value):
            raise ValueError("message must not contain control characters (other than newlines/carriage returns/tabs)")
        return value


class HistoryEntryRead(BaseModel):
    version: str
    author: str
    date: str
    message: str = ""


class DiffRead(BaseModel):
    path: str
    version_a: str
    version_b: str
    diff: str


class GraphEdgeRead(BaseModel):
    source: str
    target: str


class GraphRead(BaseModel):
    """See `moziwiki.storage.base.LinkGraph` — same shape."""

    nodes: list[str]
    unresolved: list[str]
    edges: list[GraphEdgeRead]
    page_tags: dict[str, list[str]] = Field(default_factory=dict)


class SearchHitRead(BaseModel):
    """See `moziwiki.storage.base.SearchHit` — same shape."""

    path: str
    lines: list[str] = Field(
        description=(
            "The matching lines from this page, stripped, capped per page. Empty when only the "
            "page's PATH matched the query, or when its content could not be read (see `unreadable`)."
        ),
    )
    unreadable: bool = Field(
        default=False,
        description=(
            "This page's path matched but its content could not be read (not valid UTF-8, "
            "permissions, corrupted history). Reported rather than dropped so the page doesn't "
            "silently vanish from results it genuinely belongs in."
        ),
    )


class SearchRead(BaseModel):
    query: str
    hits: list[SearchHitRead]
    truncated: bool = Field(
        description=(
            "The result was cut off at `limit` pages -- there may be more matches. Scanning stops "
            "at the limit, so this is not a count of what was skipped."
        ),
    )


class TitleRead(BaseModel):
    name: str
    url: str


class SectionRead(BaseModel):
    id: str = Field(description="What follows `#` in a link to it, not yet percent-encoded.")
    text: str


class PageSectionsRead(BaseModel):
    """A page and the headings its "On this page" list has."""

    path: str
    url: str
    sections: list[SectionRead]


class CheckLinksRequest(BaseModel):
    """Body for `POST /check-links` — content that has not been written yet."""

    content: str = Field(
        description=(
            f"The markdown to check. Need not correspond to any saved page. Capped at "
            f"{_MAX_CONTENT_BYTES} UTF-8 bytes, the same cap `PUT /pages/{{path}}` applies to the "
            f"field of the same name."
        ),
    )
    path: str = Field(
        default="",
        description=(
            "The page this content is destined for, so a self-link resolves. Pass it when editing "
            "an existing page; omit it for a draft that has no home yet."
        ),
    )

    @field_validator("content")
    @classmethod
    def _content_must_not_exceed_byte_cap(cls, value: str) -> str:
        # The SAME cap `PageWriteRequest.content` carries, and deliberately
        # not a tighter one -- found auditing this in round 52, where this
        # field had no bound of any kind. The rationale written on
        # `_MAX_CONTENT_BYTES` ("so a single PUT can't force the server to
        # buffer an unbounded body in memory before anything gets to reject
        # it") applies verbatim here, and this route does strictly MORE
        # per-byte work with the body than the PUT does: `unresolved_links()`
        # runs the whole masking/extraction pipeline over it and
        # `unresolved_assets()` runs the asset scan, both before any answer
        # exists. Re-measured for round 52 through the real app, one request
        # at a time, on a body of `[[x]] some words here` lines: 0.25 MB ->
        # 0.7 s at a 103 MB process peak, 1 MB -> 2.7 s / 130 MB, 4 MB ->
        # 9.8 s / 238 MB -- linear in both, and the PUT of the same body is
        # a 422 in milliseconds. Unbounded, that slope puts a 200 MB body at
        # several minutes of CPU and several GB of RSS in the one worker
        # this deployment is documented to run, with no authentication in
        # front of it (there is none in this POC).
        #
        # Not tighter than the write cap, because the two have to agree: this
        # route's whole purpose is to check content that is ABOUT to be
        # PUT, so a body the write surface would accept must be checkable.
        # A cap here that bit first would refuse honest traffic and send the
        # caller to save the page unchecked, which is worse than the cost it
        # saves.
        size = len(value.encode("utf-8"))
        if size > _MAX_CONTENT_BYTES:
            raise ValueError(
                f"content is too large ({size} UTF-8 bytes) -- the cap is {_MAX_CONTENT_BYTES} bytes",
            )
        return value


class CheckLinksRead(BaseModel):
    unresolved: list[str] = Field(
        description=(
            "Wikilink targets that resolve to no real page, normalized (a trailing `.md` appended) "
            "and deduplicated -- `[[Ghost]]` and `[[Ghost.md]]` report once, as the one missing "
            "page they are. Same-document anchors (`[[#Heading]]`) are not included: they name no "
            "target page. Frontmatter `aliases:` are honoured, so an alias-form link is NOT "
            "reported (see docs/SPEC.md §8)."
        ),
    )
    unresolved_assets: list[str] = Field(
        description=(
            "Attachment embeds (`![[diagram.png]]`) that name no file in the vault, NFC-normalized "
            "and deduplicated. Separate from `unresolved` because a missing attachment is not a "
            "missing page: listing it there would report `diagram.png.md` and ask for a page that "
            "should never exist. An AMBIGUOUS target appears here too -- the renderer refuses to "
            "choose between two same-named attachments (docs/SPEC.md §4.10 D4), so the embed is "
            "broken on the page and this says so. Always empty on a backend that cannot enumerate "
            "attachments."
        ),
    )
    ok: bool = Field(
        description=(
            "Both `unresolved` and `unresolved_assets` are empty. Advisory only — nothing here "
            "blocks a write. A page whose only problem is a broken image is NOT ok: nothing else "
            "in the stack reports that one, since a browser just draws a broken image."
        )
    )


#: The `POST /preview` body cap, and deliberately NOT `_MAX_CONTENT_BYTES`.
#:
#: This route first shipped sharing the write cap, on an argument that read
#: well and was wrong: "the editor previews exactly what it is about to PUT,
#: so a body the write surface accepts must be previewable." That reasons
#: about the REQUEST and the two routes really are alike there. The costs are
#: not, because the RESPONSES are nothing alike: `check_links` answers with a
#: bounded list of names however large the body is, while this answers with a
#: rendered document that grows WITH it -- and not one-for-one.
#:
#: Measured, worst realistic shape (`[[g]]\n` repeated, an unresolved
#: wikilink -- the densest of seven shapes tried; `#tag` was 15.3x and a task
#: item 13.3x): **the HTML is 15.5x the markdown.** At the 20 MB write cap
#: that is one unauthenticated request costing **23.5 s of CPU, a 310 MB
#: response and 2.8 GB of peak RSS**, in the single process that serves every
#: reader (AGENTS.md: "One worker, one process, per WIKI_ROOT"). The same
#: body through `check-links` is ~8 s and answers with almost nothing.
#:
#: So the cap here counts the input but is CHOSEN from the output, which is
#: the same correction `office.py`'s `_MAX_CELLS` needed: a budget spent in a
#: different unit than the one the work is emitted in bounds nothing. At 1 MB
#: the worst case is 1.2 s / 15.5 MB / 171 MB RSS (measured), and the headroom
#: over real content is ~11x -- this project's own vault is 114 pages whose
#: largest is 92,234 bytes.
#:
#: What this costs, stated plainly rather than argued away: a page above 1 MB
#: cannot be previewed live. The editor checks the size itself and says so
#: instead of firing requests that 422 (see templates/js/editor.js), and
#: SAVING such a page is untouched -- `edit_save.js` talks to `PUT
#: /pages/{path}`, which still takes the full `_MAX_CONTENT_BYTES`. A preview
#: that refuses a document the write surface accepts is a real gap; a preview
#: that lets one anonymous request stall the wiki for 23 seconds is a worse
#: one, and unlike this gap it is silent.
_MAX_PREVIEW_BYTES = 1_000_000


class PreviewRequest(BaseModel):
    """Body for `POST /preview` — content that has not been written yet.

    The same request shape as `CheckLinksRequest` above, deliberately: both
    exist so the browser editor can ask about markdown that has no page
    behind it yet, and an editor that had to describe its draft two different
    ways to two routes on the same keystroke would be the smell, not the
    symmetry. The two do NOT share a size cap, though — see
    `_MAX_PREVIEW_BYTES` for why the identical request shape says nothing
    about the cost of answering.
    """

    content: str = Field(
        description=(
            f"The markdown to render. Need not correspond to any saved page. Capped at "
            f"{_MAX_PREVIEW_BYTES} UTF-8 bytes — LOWER than the {_MAX_CONTENT_BYTES} `PUT "
            f"/pages/{{path}}` accepts, because the rendered HTML runs to 15.5x the markdown "
            f"that produced it and the write surface's cap bounds nothing at that ratio."
        ),
    )
    path: str = Field(
        default="",
        description=(
            "The page this content is destined for. It is what makes a same-note `![[#Heading]]` "
            "and a self-link resolve the way they will once the page is saved. Pass it when "
            "editing an existing page; omit it for a draft that has no home yet."
        ),
    )

    @field_validator("content")
    @classmethod
    def _content_must_not_exceed_byte_cap(cls, value: str) -> str:
        # UTF-8 BYTES, not `Field(max_length=...)`, for the reason
        # `_MAX_CONTENT_BYTES` documents: Pydantic's `max_length` counts
        # Unicode CODE POINTS, so a Korean or emoji body sails past a cap
        # meant to bound what the server buffers. The size itself is
        # `_MAX_PREVIEW_BYTES` and is argued there.
        size = len(value.encode("utf-8"))
        if size > _MAX_PREVIEW_BYTES:
            raise ValueError(
                f"content is too large to preview ({size} UTF-8 bytes) -- the cap is "
                f"{_MAX_PREVIEW_BYTES} bytes. The page can still be saved; "
                f"`PUT /pages/{{path}}` takes up to {_MAX_CONTENT_BYTES}.",
            )
        return value


class PreviewRead(BaseModel):
    html: str = Field(
        description=(
            "The rendered article fragment, byte-identical to what `GET /wiki/{path}` puts inside "
            'its `<article id="page-content">` for the same content. Produced by this app\'s own '
            "renderer with `escape=True`, so raw HTML typed into the page arrives here as escaped "
            "text -- the same output `view_page.html` already renders unescaped, which is what "
            "makes it safe for a client to inject. Rendering markdown in the BROWSER instead is "
            "the thing this endpoint exists to avoid: no third-party renderer knows this vault's "
            "wikilinks, transclusion, callouts, block refs or tags, so its preview would disagree "
            "with the page the author is about to save."
        ),
    )
    needs_katex: bool = Field(
        description=(
            "The fragment contains math this app renders client-side (docs/SPEC.md §5.3.2 Tier 3). "
            "A caller displaying the HTML has to load KaTeX for it to become math, exactly as "
            "`view_page` does -- see `templates/katex_head.html`."
        ),
    )
    needs_mermaid: bool = Field(
        description=(
            'The fragment contains a `<pre class="mermaid">` diagram source. Reported '
            "separately from the other two because the bundle behind it is by far the largest "
            "asset this app can send a browser, and a caller must not load it speculatively."
        ),
    )
    needs_office: bool = Field(
        description=(
            "The fragment contains an Office attachment chip (`![[report.xlsx]]`). Its dialog is "
            "driven by a delegated document-level click handler, so a caller that has already "
            "loaded that script once does not need to load it again when this flips back on."
        ),
    )


class AssetUploadRead(BaseModel):
    path: str = Field(
        description=(
            "Where the attachment was stored, relative to the vault root — always under "
            "`attachments/` (docs/SPEC.md §4.10 D7). NOT necessarily built from the name that was "
            "uploaded: an upload never overwrites, so a colliding name is stored with a numeric "
            "suffix and this is where it actually went."
        ),
    )
    embed: str = Field(
        description=(
            "The markdown that embeds it — `![[name.ext]]`. Given rather than left to the caller "
            "to assemble, because the shortest form that RESOLVES is not a property of the "
            "filename: it depends on whether another attachment shares the basename."
        ),
    )
    renamed: bool = Field(
        description=(
            "The stored name differs from the uploaded one, because something was already there. "
            "Worth telling a person about — they asked for `report.xlsx` and got `report-1.xlsx`, "
            "and the file they may have meant to replace is still the one every existing "
            "`![[report.xlsx]]` points at."
        ),
    )


class AmbiguousTargetRead(BaseModel):
    """One wikilink spelling that names more than one page."""

    target: str = Field(
        description=(
            "For `filename`, the spelling as resolution sees it, carrying `.md` -- that is "
            "what `[[Foo]]` becomes, and writing either form reaches this entry. For `alias`, "
            "the frontmatter `aliases:` entry as declared, with no `.md`: an alias is a name, "
            "not a filename."
        )
    )
    kind: AmbiguousTargetKind = Field(
        description=(
            "Which of the two tie-breaks decides this one. `filename` is the same-basename "
            "case; `alias` is two pages declaring the same `aliases:` entry, reached only for "
            "a target filename resolution already failed on."
        )
    )
    candidates: list[str] = Field(description="Every page this spelling could name, sorted.")
    resolves_to: str = Field(
        description=(
            "The one it actually resolves to today: whichever path sorts first. Deterministic "
            "and arbitrary -- that is the point of reporting it."
        )
    )


class AmbiguousTargetsRead(BaseModel):
    """Response of `GET /ambiguous-targets`."""

    targets: list[AmbiguousTargetRead] = Field(
        description=(
            "Link spellings the tie-break decides. These links are NOT broken -- they resolve, "
            "every time, to the same page -- and that is the problem: alphabetical accident "
            "decides which one. GPC-185's open tie-break (docs/SPEC.md §8), reported for BOTH "
            "places it lives -- same basename and same declared alias. Empty is the expected "
            "answer; it stops being empty the moment two pages share a name. A collision "
            "involving a page whose content cannot be read is invisible on the alias half, "
            "which `alias_index()` skips by design. "
            "Attachments are excluded on purpose: their side refuses to choose rather than "
            "picking (§4.10 D4), so they fail visibly at the point of use instead."
        )
    )
    pages: int = Field(description="Pages considered.")


class ExternalChangeRead(BaseModel):
    """One page whose history outlived its file."""

    path: str = Field(description="The page path whose history has no live file.")
    version: str = Field(description="The last version recorded before the file went away.")
    author: str = Field(description="Who wrote that last version.")
    date: str = Field(description="When that last version was written.")
    verdict: ExternalChangeVerdict = Field(
        description=(
            "A GUESS, never an observation: `deleted` (no live page holds this content), "
            "`renamed` (exactly one live page does and it looks new), or `unclear` (more than "
            "one candidate, or one this cannot responsibly claim). Read `reason` before acting."
        )
    )
    moved_to: str | None = Field(
        default=None,
        description="Set only for `renamed`: the live page this history most likely belongs to.",
    )
    reason: str = Field(description="Why this verdict, in words -- the sentence a person needs to decide.")


class ExternalChangesRead(BaseModel):
    """Response of `GET /external-changes`."""

    changes: list[ExternalChangeRead] = Field(
        description=(
            "ADVISORY. History with no live page, minus the cases the wiki itself explains "
            "(`[deleted]` and `[moved to ...]` tombstones are deliberate, not external). Each "
            "entry carries a guessed `verdict` and the `reason` for it. Nothing here has been "
            "acted on, and a person applies it by hand. A `deleted` entry is cleared by one "
            "`DELETE /pages/{path}` sent with NO `If-Match`, which records a real tombstone and "
            'removes nothing -- the file is already gone. Any `If-Match`, including `"*"`, is '
            "412 instead: the page has no live representation for a precondition to match, and "
            "the 412 body echoes the same version on both sides for that reason. A `renamed` "
            "entry needs the file renamed BACK to `path` outside the wiki first, and then "
            "`POST /pages/{path}/move` to `moved_to`; moving from `path` as it stands is 404 "
            "for the same missing-file reason."
        )
    )
    scanned: int = Field(description="History entries examined -- those with no matching live page.")
    unscanned: list[str] = Field(
        description=(
            "What could not be examined, in either direction. A live page whose content could "
            "not be read cannot be matched, which biases toward `deleted`: a history that "
            "really was a rename OF it is reported as a deletion. A history that could not be "
            "read produces no entry at all -- the worse shape, since silence reads as nothing "
            "having happened."
        )
    )
    complete: bool = Field(
        description="False when `unscanned` is non-empty. A `deleted` verdict is only as good as this."
    )


class OrphanAssetsRead(BaseModel):
    """Response of `GET /orphan-assets`."""

    orphans: list[str] = Field(
        description=(
            "ADVISORY. Attachment paths for which no reference was FOUND, sorted -- not "
            "attachments proven unused. Verify each before deleting, never treat an entry as a "
            "verdict: attachments have no version history, so acting on a wrong one cannot be "
            "undone here. References are read from the RENDERED page, so anything a browser "
            "fetches counts -- markdown images, reference-style definitions, wikilink embeds. "
            "An ambiguous embed counts as referencing EVERY candidate it could name, so two "
            "same-named attachments never both land here merely because the renderer refuses "
            "to choose (docs/SPEC.md §4.10 D4)."
        ),
    )
    assets: int = Field(
        description=(
            "Attachments CONSIDERED, referenced or not -- only files this wiki can actually "
            "show (docs/SPEC.md §4.10 D5). A `.canvas` or a `.zip` is in the vault but not in "
            "this count, because `/assets/*` will not serve it and no embed can render it."
        )
    )
    scanned: int = Field(description="Pages whose content was read to build the reference set.")
    unscanned: list[str] = Field(
        description=(
            "Pages this call could not fully examine -- not valid UTF-8, dropped once the "
            "aggregate scan budget was spent, too large to render, a render that failed, a "
            "render that exhausted the scan-wide transclusion budget, or a page gone from disk "
            "between the snapshot and its read (a delete and a rename look identical here, so "
            "both count). Some of their references were never seen, so an attachment only they "
            "use can appear in `orphans` wrongly. Names rather than a count, because the useful "
            "next step is to go look at them. A page here may still be counted in `scanned`."
        ),
    )
    complete: bool = Field(
        description=(
            "`unscanned` is empty, so no page was skipped for being unreadable or over the scan "
            "budget. Necessary for `orphans` to be trustworthy, NOT sufficient: a reference can "
            "still live in a file this scan never opens (a `.canvas`, a `.txt`, a `NOTES.MD` whose "
            "suffix case keeps it out of the page listing), and the answer is point-in-time -- a "
            "page saved a second later can start using a file listed here. Carried rather than "
            "derived: a property this dangerous to get wrong should not be recomputed per caller."
        ),
    )


class MoveRequest(BaseModel):
    """Body of `POST /pages/{path}/move`."""

    to: str = Field(description="The page's new path, relative to WIKI_ROOT (e.g. `docs/New-Name.md`).")
    rewrite_links: bool = Field(
        default=False,
        description=(
            "Point every `[[wikilink]]` that named the old path at the new one, each as its own "
            "ordinary commit. Off by default: the affected pages are reported either way, and "
            "rewriting other people's pages is a decision worth making explicitly. Links written "
            "as a frontmatter `aliases:` name are never rewritten -- the alias travels with the "
            "page and keeps working."
        ),
    )


class MoveRead(BaseModel):
    """What `POST /pages/{path}/move` did."""

    path: str = Field(description="The page's new path.")
    old_path: str = Field(description="Where it was.")
    version: str = Field(
        description=(
            "The moved page's current version at its new path. The history came with it, so this "
            "continues the page's existing numbering rather than restarting at 1.0."
        ),
    )
    tombstone_version: str = Field(
        description=(
            "Version of the `[moved to ...]` commit left at the old path, so following an old "
            "link leads somewhere. Empty if the tombstone could not be written -- the move itself "
            "still succeeded."
        ),
    )
    backlinks: list[str] = Field(
        default_factory=list,
        description=(
            "Pages that linked to the old name. Reported whether or not they were rewritten: with "
            "`rewrite_links` off these are the pages whose links just went red."
        ),
    )
    rewritten: list[str] = Field(
        default_factory=list,
        description=(
            "The subset of `backlinks` whose content actually changed. A page can be a backlink "
            "and not be rewritten -- it links via an alias, its only mention is inside a code "
            "block, or the link text was already correct (moving between folders without "
            "renaming changes nothing, since resolution keys on filename)."
        ),
    )


class ReconcileFailureRead(BaseModel):
    path: str
    reason: str = Field(description="The storage error's own client-facing message.")


class ReconcileRead(BaseModel):
    """What one `POST /reconcile` sweep found and did."""

    scanned: int = Field(
        description=(
            "Pages the sweep set out to examine -- the size of the page listing taken when it "
            "started. A page DELETED or MOVED between that listing and the sweep reaching it is "
            "still counted here, and is examined by nothing: see `in_sync`."
        ),
    )
    captured: list[PageSummary] = Field(
        default_factory=list,
        description=(
            "Pages whose live `.md` file disagreed with history and has now been committed as a "
            "version of its own. Each entry IS that new version -- authored `(external edit)`, "
            "since whoever made the edit did not make it through this API."
        ),
    )
    skipped: list[str] = Field(
        default_factory=list,
        description=(
            "Pages whose live file exists but is not valid UTF-8, so there was nothing commitable "
            "to capture. These are NOT in sync -- they may still carry an out-of-band edit that no "
            "version records; they simply cannot be captured as text."
        ),
    )
    failed: list[ReconcileFailureRead] = Field(
        default_factory=list,
        description=(
            "Pages that errored. One page failing does not stop the sweep -- a page that cannot be "
            "captured is exactly a page still at risk, so the rest of the wiki is still swept."
        ),
    )
    in_sync: int = Field(
        description=(
            "`scanned` minus everything above. Normally all of them; a sweep that captures "
            "nothing is the expected steady state. Read it as an UPPER BOUND on the pages "
            "verified to match history, not as a count of them: this number is computed by "
            "subtraction, and a page whose live file vanished between the sweep's opening page "
            "listing and the sweep reaching it lands in none of `captured`/`skipped`/`failed`, "
            "so it is counted here despite never having been examined. That is an ordinary "
            "outcome on a wiki people are editing -- delete a page, or move one, while a sweep "
            "is running. It is also one-directional in the other sense the sweep's own docstring "
            "describes: a page written AFTER the sweep passed it is in no count at all."
        ),
    )


class ErrorDetail(BaseModel):
    """The actual shape of EVERY error response this API returns --
    `{"detail": "<message>"}` -- used only to correct the generated OpenAPI
    schema, never imported/used at runtime (moziwiki/errors.py builds these
    responses directly as dicts, not via this model).

    Found auditing this in round 23: moziwiki/errors.py's own
    RequestValidationError handler deliberately normalizes every 422 body
    to this exact shape (see that handler's docstring: "the same
    {"detail": <string>} shape every other error in this app already
    uses"), but FastAPI's automatic OpenAPI generation still declares the
    422 response for every parameterized route using its own DEFAULT
    `HTTPValidationError` component -- which requires `detail` to be an
    ARRAY of `{loc, msg, type, ...}` objects, not a string. The documented
    schema was actively WRONG (not just incomplete) for every route with
    any validated parameter or body -- effectively this API's entire
    surface -- and any client generated from the spec (openapi-generator,
    orval, etc.) would build a `detail: object[]` type that fails to parse
    the real string value returned at runtime. Wired in via each router's
    own `responses={422: {"model": ErrorDetail}}` (see routers/pages.py,
    routers/assets.py, and routers/wiki.py -- the last one added in round
    24, having been missed when the other two got this fix in round 23),
    which overrides FastAPI's per-status-code default for exactly this one
    code, for exactly the routes that need it.
    """

    detail: str


class ConflictErrorDetail(ErrorDetail):
    """The actual shape of a 412 Precondition Failed response --
    `moziwiki/errors.py`'s `PageConflictError` handler adds two fields no
    other error response in this API has, on top of the usual `detail`
    string (see that handler's own docstring on why 412, not 409). Used
    to correct the OpenAPI schema for the three routes that take an RFC
    7232 precondition and can therefore fail one -- `PUT` and `DELETE
    /pages/{path}` (If-Match/If-None-Match against the page itself) and
    `POST /pages/{path}/move` (If-Match against the SOURCE page); see
    their own `responses=` in routers/pages.py. This docstring named only
    the first two, and called them "the only ones that can ever return
    this shape", until the move route was found auditing this in round
    47: it had been declaring and returning this body since it shipped."""

    expected_version: str | None
    current_version: str | None
