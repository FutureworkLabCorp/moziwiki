"""MCP server exposing this wiki to AI agents (GPC-190 follow-on).

**A thin adapter, on purpose.** Every tool below delegates to a
`WikiStorage` method -- `search()`, `unresolved_links()`, `write_page()`.
None of the logic lives here. That boundary was drawn deliberately, after
a first version got it wrong: `search` and `check_links` were originally
implemented *inside* this module, which meant an AI agent could search the
wiki and a human with a browser could not (the web UI had no search at
all). Capability belongs in the storage layer, where the HTML views, the
JSON API and this surface all reach it. What belongs HERE is only what is
genuinely specific to talking to a model.

Which is three things, and it's worth being precise about each:

1. **The writing conventions travel with the server.** `instructions`
   below, and each tool's own docstring, are what make an agent write
   *this* wiki's dialect -- filename-exact wikilinks, `> [!type]`
   callouts, ```` ```mermaid ```` -- rather than generic Markdown. A REST
   API structurally cannot push that: an OpenAPI `description` is only
   read if the client fetches the schema, and a CLAUDE.md only works for
   one client and has to be copied around by hand. This is the real reason
   this module exists.

2. **No tool on this surface can silently clobber.** `create_page` sends
   `If-None-Match: *`; `update_page` requires the `version` its caller got
   from `read_page` as `base_version` (`If-Match`). A stale read is
   rejected rather than applied on top.

   This used to be a property of THIS SURFACE only -- `PUT /pages/{path}`
   accepted an unconditional write, so an agent reaching for curl instead
   of MCP bypassed it entirely. It now holds wiki-wide: an unconditional
   write or delete that would destroy an existing page is refused with 428
   (RFC 6585 §3) -- see `Settings.require_write_preconditions`. What these
   tools still add is that the guarantee is unavoidable HERE. There is no
   tool to omit the header from, so a model never has to receive a 428 and
   work out what to do about it.

3. **Every argument is checked HERE, because a model is what supplies
   it.** `WikiStorage` is deliberately a mechanism and validates only
   `path`; the rules for everything else live on the HTTP path, in
   FastAPI's `Query`/`Header` declarations and `schemas.PageWriteRequest`
   -- none of which run for a tool call. So each `_checked_*` helper below
   restates one of those rules rather than adding a new one: `limit`'s
   bounds (`_checked_limit`), `base_version`'s refusal of an `If-Match`
   wildcard (`_checked_if_match`), and, from round 51, `author`'s length
   and character class (`_checked_author`) plus `content`/`message`'s
   (`_checked_free_text`). This is the one place where "a thin adapter"
   does NOT mean "pass it through": between the model and
   `rcs.commit(author=..., log=...)` there is nothing else.

Mounted only when `WIKI_MCP_TOKEN` is set -- see `main.py`. That is a
deliberate secure default: this endpoint can write, and unlike the rest of
the app (POC-scope, `X-Wiki-Author` trusted, no auth -- GPC-188) it is new
surface, so it does not get to be the thing that ships unauthenticated by
accident.
"""

from collections.abc import Callable
from typing import Any, TypeVar

import anyio.to_thread
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from starlette.types import ASGIApp, Receive, Scope, Send

from moziwiki import __version__
from moziwiki.config import _has_control_character, get_settings
from moziwiki.dependencies import _local_storage
from moziwiki.schemas import _MAX_MESSAGE_BYTES, _has_dangerous_control_character
from moziwiki.storage.base import WikiStorage
from moziwiki.storage.exceptions import PageConflictError, WikiStorageError
from moziwiki.storage.local import LocalFileStorage

#: The same bounds `routers/wiki.py` declares as `Query(ge=1, le=200)` /
#: `Query(ge=1)` on the HTTP surface. Restated here because this surface
#: gets its arguments from a MODEL, and nothing between the model and the
#: storage call validates them -- see `_checked_limit`.
_MAX_SEARCH_LIMIT = 200

#: The same cap `dependencies.get_author()` enforces on `X-Wiki-Author`,
#: for the same reason `_MAX_SEARCH_LIMIT` is restated above -- see
#: `_checked_author`. Restated rather than imported because the HTTP one is
#: a literal inside that function's body, so there is nothing to import;
#: `test_the_author_cap_is_the_same_two_hundred_characters_on_both_write_surfaces`
#: is what keeps the two from drifting apart, by driving both surfaces at
#: the boundary.
_MAX_AUTHOR_CHARS = 200

INSTRUCTIONS = """\
An Obsidian-style wiki, version-controlled per page with SimpleRCS.

Before writing anything, search first. This wiki is one interlinked
corpus, not a folder of independent documents -- the most common failure
mode by far is adding a second page about something that already has one.
Prefer extending an existing page over creating a neighbour.

Markup conventions (this wiki, not generic Markdown):

- `[[Page Name.md]]` links. A target resolves by FILENAME first, then by any
  trailing part of the path (`[[b/Deep]]` finds `a/b/Deep.md`), then by a
  page's own `aliases:` frontmatter, and last the way GitHub Wiki does, with
  `-` and a space interchangeable: `[[System Overview]]` finds
  `System-Overview.md`. A link resolving to nothing renders as a red link and
  is silently wrong, so run `check_links` before you write.
- GitHub Wiki links work too and count as links everywhere: `[text](Page-Name)`,
  `[text](Page-Name#heading)`, and `[[text|Page-Name]]` when `text` names no
  page. Prefer `[[Page-Name|text]]` in new content.
- Write the SHORTEST form that names one page. Use the bare filename unless two
  pages share it, and only then add enough leading path to disambiguate -- a
  fully-qualified link is not safer, it is just longer, and it breaks when the
  page moves. Under-qualifying is not caught: two tied candidates (same
  filename in two folders, or the same trailing path) resolve to whichever
  sorts first alphabetically, silently -- not an error, and not something
  `check_links` catches either, since the link DOES resolve. A link that
  works today can point at the wrong one of two same-named pages tomorrow if
  a third one is added ahead of it in sort order. `ambiguous_targets` is the
  one thing that sees this; check it when a name feels common.
- `[[Page.md#Heading]]`, `[[#Heading]]` (same page), `[[#^block-id]]`.
- `![[Page.md]]` ON A LINE OF ITS OWN embeds and actually pulls the content
  in (transclusion), so it is not a cheap cross-reference -- use a plain
  `[[link]]` unless you mean for the text to appear inline. ONLY that block
  position transcludes. The same `![[Page.md]]` written inside a list item, a
  table cell, a blockquote, a heading, a callout body, inside emphasis or
  anywhere mid-sentence renders as a labelled LINK (`↳ embeds Page.md`) and
  pulls in nothing -- so a table whose cells are `![[...]]` is a column of
  links, not of content. Put the embed on its own line, or write `[[Page.md]]`
  and mean it.
- `![[diagram.png]]` with a media extension is an ATTACHMENT, not a page. The
  extension has to be one of: png jpg jpeg gif svg webp avif pdf mp4 webm ogv
  mp3 wav m4a ogg flac xlsx docx. Anything else -- `.heic`, `.mov`, `.zip`,
  `.xls`, `.doc` -- is read as a PAGE name, so `![[photo.heic]]` asks for a
  page called `photo.heic.md`.
- `![[report.xlsx]]` / `![[report.docx]]` render as a file link that opens a
  readable preview of the file's contents in a dialog, with a download button.
  The preview is an approximation and says so: colours, fonts, images and
  currency formats are dropped, a long sheet or document is cut short, and a
  formula cell shows the value saved with the file.
- The `!` is what makes it an attachment. `[[report.pdf]]` without it is a link
  to a page named `report.pdf.md`, which is almost never what you want. To
  offer a file for download, write `[the report](/assets/attachments/report.pdf)`.
- Ordinary markdown renders the same file: `![alt](/assets/attachments/x.png)`.
  It is NOT equivalent for checking, though -- among ATTACHMENT references
  `check_links` inspects only the `![[...]]` form, so a broken markdown image
  passes silently. Prefer `![[...]]` for anything you want checked.
- `> [!note]` / `> [!warning]` etc. callouts; a trailing `-` on the marker
  (`> [!note]-`) makes it start collapsed. Do NOT put markdown in a
  callout's TITLE line -- backticks there render literally. Put it in the
  body.
- `#tag` inline, or `tags:` in YAML frontmatter. Both feed the same index.
- `<<TitleIndex()>>`, `<<PageList(Plan)>>`, `<<RecentChanges(10)>>` on a line of
  their own list pages, and stay current. Use one instead of writing such a
  list out. `get_backlinks` and `/graph` do not see the links they show.
- ```` ```mermaid ```` for diagrams, `$...$`/`$$...$$` for math.
- `^block-id` at the end of a PARAGRAPH to make it linkable. A bullet's
  paragraph counts, but only in a LOOSE list (a blank line between items).
  In a TIGHT list (no blank line) the item has no paragraph to hang the id
  on, so there the marker renders as literal visible text.
- In a GFM table cell, escape any pipe you mean as content -- everywhere but
  the one place named at the end of this bullet. Unescaped, it starts a new
  cell, so what follows lands in the wrong column (surplus cells are folded
  into the last one). A wikilink's DISPLAY pipe is the usual way to hit this,
  and it is escaped like every other content pipe:
  `[[Page.md\\|shown]]`, `[[Page.md#Heading\\|shown]]`,
  `[[Page.md#^blk\\|shown]]` and `![[logo.png\\|label]]` all keep the table AND
  address exactly what they would outside it. The renderer removes that one
  backslash before anything reads the link, so it never lands in the page
  name, the heading, the block id or the attachment filename, and `/graph`,
  `check_links` and the red-link styling all see the target you wrote. You do
  not have to drop the alias, and there is no shape that needs a `#heading` to
  be safe.
  The one place the escape is NOT removed is inside the ALIAS TEXT -- the
  part AFTER the display pipe, and the label of an `![[...]]` embed.
  `[[Page.md\\|a\\|b]]` keeps the table and links to the right page, but the
  reader is shown `a\\|b`, backslash and all, and `![[logo.png\\|a\\|b]]` puts
  the same backslash in the image's alt text. No spelling puts a bare `|`
  inside an alias in a table: put the pipe OUTSIDE the link -- `[[Page.md\\|a]]
  \\| b`. (This is not a table wart. The backslash is visible in a paragraph
  too, so it is worth avoiding in an alias anywhere.)
  Two spellings are still a literal backslash, both deliberately: `\\\\|` is an
  escaped BACKSLASH followed by a LIVE pipe, so it splits the cell -- write
  `\\|` if you meant the pipe -- and `\\ |` has a space between the two, which
  escapes nothing.

Attachments:

- You cannot upload one. Files arrive in the vault by other means (someone
  drops them in, Obsidian saves them). Your job is to reference them
  correctly, not to create them.
- `check_links` reports them on a SEPARATE list, `unresolved_assets`. A name
  there means no ONE file answers to it, and there are three reasons, with
  different remedies:
  - It is missing. Reference something that exists, or leave it alone.
  - Two FOLDERS hold that filename. Qualify it (`![[design/logo.png]]`)
    rather than renaming anything.
  - Two files have the SAME name spelled differently -- one composed, one
    decomposed Unicode, which a filesystem can hold as two files.
    Qualifying does not help here, because both of them answer to the
    qualified name too. Nothing you can write fixes it: say so, and leave
    the renaming to a person.
- NEVER "fix" a name that looks like a filename by creating a page for it --
  not from `unresolved_assets`, and not from `unresolved`, where a
  `photo.heic.md` or `report.pdf.md` appears when the extension is outside the
  embeddable set or the `!` is missing. Such a page must not exist.
- Among ATTACHMENT references `check_links` inspects only the `![[...]]` form
  (it checks ordinary `[[page]]` links as usual). A broken
  `![alt](/assets/...)` image is NOT reported, so a clean result is not proof
  that every image on the page works.
- `ok` is false when either list is non-empty. A page whose only problem is a
  broken image is not ok: nothing else will tell you, because a browser draws
  a broken image without complaining.
- `orphan_assets` lists attachments no page appears to reference. It is
  ADVISORY -- see that tool's own description before you repeat its output,
  and never recommend deleting from it.
- `ambiguous_targets` lists bare names that no longer identify one page. If a
  name you are about to link is on it, write enough path to disambiguate --
  the link would otherwise resolve to whichever page sorts first.
- `external_changes` lists pages deleted or renamed outside this wiki, which
  `reconcile` cannot see. Check it when `check_links` reports broken links you
  cannot explain: a page renamed in Obsidian leaves every link to it dead
  while the page itself is fine under a new name. Also ADVISORY, and its
  verdicts are guesses -- report them, do not act on them unasked.

Writing:

- `create_page` for a page that does not exist; `update_page` for one that
  does. Both refuse to overwrite someone else's concurrent edit, so pass
  `update_page` the `version` you got from the `read_page` you based your
  edit on -- do not guess it, and do not reuse one from earlier in the
  session.
- Writing content identical to what is already stored is a no-op: it
  creates no version and does not appear in recent changes. You do not
  need to avoid it, but you also gain nothing by re-sending an unchanged
  page.
"""

mcp = MCPServer(
    name="moziwiki",
    title="MoziWiki",
    instructions=INSTRUCTIONS,
    version=__version__,
)


def _storage() -> WikiStorage:
    """The same memoized `LocalFileStorage` every HTTP route uses.

    Goes through `_local_storage`, not a fresh construction: the per-page
    lock table that makes writes safe under concurrency lives on the
    INSTANCE (see dependencies.py), so an MCP tool holding its own second
    instance would be locking against nothing -- a write arriving over MCP
    and one arriving over HTTP for the same page would not exclude each
    other at all.
    """
    settings = get_settings()
    return _local_storage(str(settings.root), settings.history_dirname, settings.engine, settings.rcs_dir)


_T = TypeVar("_T")


async def _run(fn: Callable[[], _T]) -> _T:
    """Runs a blocking storage call off the event loop.

    Every `WikiStorage` method is synchronous filesystem I/O (SimpleRCS
    operates on real file handles), and MCP tools are awaited on the event
    loop -- so calling one directly would block every other in-flight
    session, not just this one. The HTTP side gets this for free by
    declaring its route handlers `def` rather than `async def` (Starlette
    offloads those to a threadpool); this is the same thing done by hand.
    """
    return await anyio.to_thread.run_sync(fn)


def _checked_limit(limit: int, *, maximum: int | None = None) -> int:
    """Validates a model-supplied `limit` the way FastAPI's `Query(ge=1)`
    validates the HTTP one.

    Both `search()` and `get_recent_changes()` apply `limit` as a plain
    Python slice/counter, where a non-positive value is silently
    MEANINGFUL rather than invalid: `[:0]` is "nothing", `[:-1]` is
    "everything except the oldest entry", and `search()`'s own
    `len(hits) >= limit` guard exits before the first page is even read.
    `routers/wiki.py` declares `Query(ge=1)` (and `le=200` for search) so
    the HTTP surface rejects those with a 422 -- its own comment spells
    out exactly this reasoning -- but this surface passed the model's
    integer straight through, so the same call returned a confidently
    wrong answer instead of an error.

    That matters more here than it does over HTTP. An agent that gets an
    empty `hits` list reads it as "nothing in this wiki matches" and
    writes the duplicate page `INSTRUCTIONS` calls the most common
    failure mode by far -- a silently wrong answer is precisely the shape
    a model cannot recover from, where an explicit error is one it can.
    """
    if limit < 1:
        raise ToolError(f"limit must be at least 1 (got {limit})")
    if maximum is not None and limit > maximum:
        raise ToolError(f"limit must be at most {maximum} (got {limit})")
    return limit


def _checked_if_match(base_version: str, *, header: str | None = None) -> str:
    """The `If-Match` header value for a write, refused if anything in it
    reads as RFC 7232 §3.1's wildcard.

    `If-Match: *` means "matches any current representation", so a
    wildcard that reaches storage turns an optimistic-concurrency check
    into a last-write-wins overwrite -- the one thing AGENTS.md makes a
    hard rule against for this surface, and the thing `update_page`'s own
    docstring tells the agent is impossible ("there is no way to force the
    write past this check from here, by design"). A model that reads that
    and reaches for a wildcard is doing the ordinary thing; the surface
    has to be what refuses. It stays legal on the HTTP API, where a caller
    sends the header deliberately and owns the decision.

    Checked per COMMA PART, not on the whole string: round 47 wrote the
    check as `base_version.strip() == "*"` and round 48 found it one comma
    short. `_if_match_satisfied` (storage/local.py) implements the RFC's
    `"*" / 1#entity-tag` LIST as written -- it splits on `,` and any part
    that strips to `*` satisfies the precondition -- so `"1.0,*"`, `"*,*"`,
    `"*,"` and `' *,"9.9"'` each cleared a whole-string check and then
    overwrote whatever the page said now. A guard that parses its argument
    differently from the code it is guarding is not a guard; this one uses
    the consumer's unit, the part. Blank segments need no filtering
    (storage drops them as formatting artifacts) because a blank part is
    never `*`.

    `header` is the string that will actually be SENT when the caller
    builds one rather than passing `base_version` through -- which is what
    round 50 found: `move_page` sent `f'"{base_version}"'` and was never
    checked at all, so a value containing `", *, "` became the header
    `"", *, ""`, whose middle part is a bare wildcard, and the move applied
    against whatever the page said now. The quoting is what both hid the
    hole (a bare `*` becomes the ordinary tag `"*"`, so a casual probe
    passes) and opened it (nothing else could get a comma-separated
    wildcard into that header). BOTH the raw value and the built header
    are checked, so the same `_WILDCARD_BASE_VERSIONS` list refuses on
    both tools and neither the argument nor the wrapper can smuggle one
    past on its own.

    Returns the value to hand to storage.
    """
    for candidate in (base_version, base_version if header is None else header):
        if any(part.strip() == "*" for part in candidate.split(",")):
            raise ToolError(
                "base_version must be a real version from read_page, not '*' "
                "(nor a list containing one, such as '1.0,*', nor a value whose "
                "quotes and commas assemble one). A '*' would overwrite whatever "
                "the page says now, discarding any edit made since your read. "
                "Re-read the page and use its version."
            )
    return base_version if header is None else header


def _checked_author(author: str) -> str:
    """Validates a model-supplied `author` the way `dependencies.get_author()`
    validates the `X-Wiki-Author` header.

    Same argument as `_checked_limit`'s, applied to the other value this
    surface takes from a model and hands straight to
    `rcs.commit(author=...)`: nothing between the model and the storage
    call checks anything, because storage is deliberately a mechanism and
    validates only `path`. Until round 51 that meant every rule this app
    states about an author name held on the HTTP path ONLY -- and the HTTP
    path is the one with no authentication at all, so the guarded surface
    was the open one and the gated one was unguarded.

    Both of `get_author()`'s rules, and no others:

    - at most `_MAX_AUTHOR_CHARS` characters. An author name is a name, not
      prose; see that function's docstring for why 200 rather than
      `message`'s 2,000. `create_page(author='z' * 100_000)` committed a
      100,000-character author permanently, and `.srcs` history cannot be
      amended after the fact.
    - no character `config._has_control_character()` flags -- the WIDE
      check (no `\\n`/`\\r`/`\\t` either), because this is a single-line
      identifier, exactly as on the HTTP side. The concrete harm is the one
      `config._BIDI_CONTROL_CODEPOINTS` spends a paragraph on: a U+202E in
      an author name is CVE-2021-42574 Trojan Source text spoofing, it is
      not neutralised by `html.escape()`, and it reached the rendered
      `/wiki/{path}` and `/recent-changes` HTML verbatim.

    No mojibake recovery step (`dependencies._fix_latin1_mojibake`): that
    exists because HTTP header values arrive latin-1-decoded off the wire.
    A tool argument arrives as a real `str` out of the JSON body, so the
    length measured here is already the caller's intended one.
    """
    if len(author) > _MAX_AUTHOR_CHARS:
        raise ToolError(f"author must be at most {_MAX_AUTHOR_CHARS} characters (got {len(author)})")
    if _has_control_character(author):
        raise ToolError("author must not contain control characters (including bidi overrides and line separators)")
    return author


def _checked_free_text(value: str, *, field: str, max_bytes: int | None = None) -> str:
    """Validates a model-supplied `content`/`message` the way
    `schemas.PageWriteRequest`'s field validators validate the JSON body's.

    The narrow `schemas._has_dangerous_control_character()`, not
    `_checked_author`'s wide check: these are genuinely multi-line free
    text, so `\\n`/`\\r`/`\\t` are ordinary content and everything else in
    the control range -- ESC and the bidi overrides above all -- is not.
    See that function's docstring for the full reasoning; the point of
    importing it rather than restating the predicate is that the two
    surfaces cannot drift into checking different character sets.

    `max_bytes` is `schemas._MAX_MESSAGE_BYTES` for `message` and absent
    for `content`, which is not an oversight: `content`'s HTTP cap is
    20,000,000 UTF-8 bytes and the MCP SDK refuses a body over 4 MiB well
    before it, so a cap here would be a bound no request could ever reach
    and no test could ever exercise. `message` has no such backstop -- a
    100,000-byte commit message went through this surface and into history
    while the same value over HTTP was a 422.
    """
    if max_bytes is not None:
        size = len(value.encode("utf-8"))
        if size > max_bytes:
            raise ToolError(f"{field} is too large ({size} UTF-8 bytes) -- the cap is {max_bytes} bytes")
    if _has_dangerous_control_character(value):
        raise ToolError(f"{field} must not contain control characters (other than newlines/carriage returns/tabs)")
    return value


def _as_tool_error(exc: WikiStorageError) -> ToolError:
    """Maps a storage exception to the error an agent actually sees.

    `errors.py` already does this for HTTP, but its output is a status code
    plus a `{"detail": ...}` body -- an agent reading a tool result gets
    neither, so the reason has to be in the message text itself or the
    model is left guessing what to do differently on the retry. Keeps the
    exception's own message rather than replacing it: most of them are
    already written for a human reading an API response, and several carry
    their own remedy outright (`DestinationExistsError: Cannot move to
    'Q.md': a page already exists there.`, `InvalidPagePathError: ... a
    page cannot be moved onto itself`).

    This docstring used to argue that point by quoting "this page was
    modified by someone else" as the shape storage produces, "not \"412\"".
    Round 50 grepped for it: that string existed nowhere but in this
    docstring. `PageConflictError`'s real message is
    `f"Version conflict on {path!r}: expected {expected_version!r}, found
    {current_version!r}"`, and for the two commonest mistakes on a surface
    whose whole write API is a create/update split it renders a bare
    Python `None` with no remedy at all -- exactly the terse shape the
    paragraph above says it avoids:

        create_page on a page that exists    -> expected None, found '1.0'
        update_page on a page that does not  -> expected '1.0', found None

    So those two get a sentence appended, and only those two. A conflict
    between two REAL versions is an ordinary stale read, which the
    existing message already describes and whose remedy (`update_page`'s
    own docstring: re-read, re-apply, call again) is not this function's
    to restate. The sentences are keyed off the version PAIR rather than
    off which tool raised, because the pair is what says which mistake it
    was regardless of the caller.
    """
    message = f"{type(exc).__name__}: {exc}"
    if isinstance(exc, PageConflictError):
        if exc.expected_version is None and exc.current_version is not None:
            message += (
                f" -- the page already exists (version {exc.current_version!r}) and this write "
                "required it NOT to. Use update_page with that version to change it, or choose "
                "a different path."
            )
        elif exc.current_version is None and exc.expected_version is not None:
            message += " -- no page exists at that path, so there is no version to match. Use create_page to make it."
    return ToolError(message)


@mcp.tool()
async def search_wiki(query: str, limit: int = 20) -> dict[str, Any]:
    """Finds pages whose title or body contains `query` (case-insensitive).

    Use this BEFORE writing anything, to find the page that should be
    extended instead of creating a near-duplicate one.

    Returns each hit's path plus the matching lines, so a result is usually
    enough to decide whether to open the page with `read_page` at all.
    """

    def _search() -> dict[str, Any]:
        # Storage answers an empty query with an empty result -- a fine
        # contract for a library call, and the right one for the HTTP layer
        # to turn into a 422. For a model it is actively misleading: an
        # empty `hits` list reads as "nothing in this wiki matches", and the
        # agent moves on and writes the duplicate page this tool exists to
        # prevent. Say what actually happened instead.
        if not query.strip():
            raise ToolError("query must not be empty")
        checked = _checked_limit(limit, maximum=_MAX_SEARCH_LIMIT)
        # One MORE than asked for, then trimmed back: `truncated` is
        # otherwise `len(hits) >= limit`, which cannot tell "there are
        # more" from "there are exactly this many" and so reports every
        # exactly-full result set as truncated. An agent reading that
        # goes looking for a page after the last one, and there isn't
        # one.
        #
        # This comment said "`search()` stops scanning as soon as it has
        # enough, so asking for one extra costs one extra page read at
        # most", and that is the part that was wrong -- corrected in round
        # 49. `WikiStorage.search` breaks on `len(hits) >= limit`: it stops
        # at the Nth MATCH, not after N READS. Raising the limit by one
        # does not add one read, it makes the scan keep going until it
        # finds one more match -- and when there is no further match, until
        # it has read EVERY page in the wiki. Measured on a 300-page vault
        # with 3 matching pages, all of them early in the listing:
        # `search(limit=3)` reads 3 pages, `search(limit=4)` reads 300.
        # The divergence is not exotic either; it is exactly the shape this
        # `+ 1` exists for, a match count equal to the requested limit.
        #
        # Kept anyway, as a cost accepted with its eyes open: an agent told
        # "truncated" when it is not goes looking for a page that does not
        # exist, which costs a read per guess and ends in a duplicate page
        # -- the thing this tool exists to prevent. `routers/wiki.py`'s
        # `/search` does not ask for the extra one and so reads 3 where
        # this reads 300 on that same vault; a person reading an
        # exactly-full page of results in a browser can simply ask again,
        # which is the difference this tool is paying for.
        hits = _storage().search(query, limit=checked + 1)
        truncated = len(hits) > checked
        return {
            "query": query,
            "hits": [
                {"path": h.path, "lines": list(h.lines), **({"unreadable": True} if h.unreadable else {})}
                for h in hits[:checked]
            ],
            "truncated": truncated,
        }

    return await _run(_search)


@mcp.tool()
async def read_page(path: str) -> dict[str, Any]:
    """Reads a page's raw markdown, with the `version` needed to edit it.

    The returned `version` is what `update_page` wants as its
    `base_version`. Read immediately before editing rather than reusing a
    version from earlier in the session -- that is the whole point of it.
    """

    def _read() -> dict[str, Any]:
        try:
            page = _storage().read_page(path)
        except WikiStorageError as exc:
            raise _as_tool_error(exc) from exc
        return {
            "path": page.path,
            "content": page.content,
            "version": page.version,
            "author": page.author,
            "date": page.date,
        }

    return await _run(_read)


@mcp.tool()
async def list_pages(prefix: str = "") -> dict[str, Any]:
    """Lists page paths, optionally limited to those whose path STARTS WITH
    `prefix`.

    A plain string prefix, not a folder test. End it with `/` to mean a
    folder: `prefix="notes/"` lists what is inside `notes`, while
    `prefix="notes"` also matches every sibling whose name merely begins
    with those letters -- `notes-archive/old.md`, `notebook.md`.

    This sentence used to name a FOLDER rather than a string prefix, which
    is not what the code does; round 47 read that as imprecise-but-not-
    false because a caller who already knows to add the slash gets the
    folder semantics, and round 51 pointed out that nothing here told them
    to. This docstring is the tool's schema description and the only
    statement of these semantics anywhere -- no other surface in this app
    has a `prefix` parameter -- so it is the only place an agent can learn
    the slash matters.

    Paths only -- this is the cheap "what exists" call. Use `search_wiki`
    to find pages by what is in them.
    """

    def _list() -> dict[str, Any]:
        paths = [p for p in _storage().list_page_paths() if p.startswith(prefix)]
        return {"prefix": prefix, "paths": paths, "count": len(paths)}

    return await _run(_list)


@mcp.tool()
async def get_backlinks(path: str) -> dict[str, Any]:
    """Lists the pages that link TO `path`.

    Worth checking before restructuring or renaming a page's headings:
    these are the pages whose `[[link#Heading]]` anchors break if you do.
    """

    def _backlinks() -> dict[str, Any]:
        try:
            sources = _storage().get_backlinks(path)
        except WikiStorageError as exc:
            raise _as_tool_error(exc) from exc
        return {"path": path, "backlinks": sources, "count": len(sources)}

    return await _run(_backlinks)


@mcp.tool()
async def get_recent_changes(limit: int = 20) -> dict[str, Any]:
    """Lists recently edited pages, newest first."""

    def _recent() -> dict[str, Any]:
        pages = _storage().get_recent_changes(limit=_checked_limit(limit))
        return {
            "changes": [
                {
                    "path": p.path,
                    "version": p.version,
                    "author": p.author,
                    "date": p.date,
                    "message": p.message,
                }
                for p in pages
            ],
        }

    return await _run(_recent)


@mcp.tool()
async def move_page(
    path: str,
    new_path: str,
    author: str,
    rewrite_links: bool = False,
    base_version: str = "",
) -> dict[str, Any]:
    """Renames or moves a page, keeping its version history.

    Use this instead of `create_page` at the new name followed by a delete
    of the old one. That sequence looks equivalent and is not: it restarts
    the page's history at version 1.0 and strands everything the page used
    to be under a name nothing points to. This carries the history across,
    and records a `[moved to ...]` marker in the OLD path's history.

    That marker is a history entry and nothing else, so do not report it
    to anyone as a forwarding address. The old path itself is gone: from
    here `read_page` on it raises `PageNotFoundError` naming only the old
    name, `check_links` lists it as unresolved, `list_pages` and
    `get_recent_changes` show only the new name, and a reader who follows
    an old link in a browser gets "This page doesn't exist yet. Create
    this page". There is no history tool on this surface at all, so the
    marker is not reachable from any tool here -- it is read via
    `GET /pages/<old-path>/history` on the HTTP API, by a person. This
    sentence used to say the marker meant "an old link still leads
    somewhere"; round 50 drove every tool here and found nothing on this
    surface, and nothing a reader sees, that ever shows it. Set
    `rewrite_links` if you need existing links to keep working.

    Fails rather than overwrites if `new_path` is taken -- including by a
    DELETED page whose history still lives there. Read that error rather
    than retrying: a deleted page is invisible to `read_page`, so the name
    can look free while moving onto it would destroy that page's past.

    `rewrite_links` points every `[[wikilink]]` that named the old path at
    the new one. Off by default because it edits OTHER pages. Either way
    the affected pages come back in `backlinks`, so with it off you can
    see exactly which pages now have a red link and decide per page. Links
    written using a page's frontmatter `aliases:` name are never rewritten
    -- the alias moves with the page and keeps working.

    `base_version` is optional here, unlike `update_page`'s, because a move
    cannot discard anyone's work: it refuses rather than overwrite if the
    destination is taken, and an unrecorded edit at the source is captured
    before the move rather than lost. Pass it (the `version` from
    `read_page`) when the RENAME ITSELF depends on what the page currently
    says -- you read a page, concluded from its content that it should be
    called something else, and want the move to fail rather than apply if
    someone rewrote it in the meantime.
    """

    def _move() -> dict[str, Any]:
        # `author` only -- a move carries no content or message. Same check
        # `create_page`/`update_page` apply; see `_checked_author`.
        checked_author = _checked_author(author)
        try:
            result = _storage().move_page(
                path,
                new_path,
                author=checked_author,
                # `_checked_if_match`, not the bare f-string this used to
                # be -- round 50. `update_page` has refused a wildcard
                # `base_version` since round 47 (and every comma spelling
                # of one since round 48); this tool takes the same argument
                # name, feeds the same `_if_match_satisfied`, and was never
                # checked, so `base_version='", *, "'` built the header
                # `"", *, ""` and moved the page against whatever it said
                # now -- the precise outcome the paragraph above promises
                # the precondition prevents. See that helper's docstring.
                if_match=_checked_if_match(base_version, header=f'"{base_version}"') if base_version else None,
                rewrite_links=rewrite_links,
            )
        except WikiStorageError as exc:
            raise _as_tool_error(exc) from exc
        return {
            "path": result.path,
            "old_path": result.old_path,
            "version": result.version,
            "backlinks": result.backlinks,
            "rewritten": result.rewritten,
        }

    return await _run(_move)


@mcp.tool()
async def reconcile() -> dict[str, Any]:
    """Records any edit made to this wiki OUTSIDE the API as a real version.

    These pages are plain `.md` files in a directory people open directly
    (Obsidian, an editor, a synced folder), so edits arrive that never
    passed through any write tool. Reads always show the file's true
    current content, but until this runs, such an edit has no version:
    it is absent from `get_recent_changes` and from the page's history,
    and there is nothing to diff or restore it against.

    Run this when the history looks like it is missing something -- a page
    whose content is plainly newer than its last recorded version, or a
    `get_recent_changes` feed that doesn't mention work you know happened.
    It is safe to re-run and does nothing when everything is already
    recorded.

    It never changes any page's content. It only writes history, and the
    versions it creates are attributed to `(external edit)`, not to you --
    you are not the author of the edits it is recording.
    """

    def _reconcile() -> dict[str, Any]:
        try:
            report = _storage().reconcile()
        except WikiStorageError as exc:
            raise _as_tool_error(exc) from exc
        return {
            "scanned": report.scanned,
            "captured": [
                {"path": p.path, "version": p.version, "author": p.author, "date": p.date, "message": p.message}
                for p in report.captured
            ],
            "skipped": report.skipped,
            "failed": [{"path": f.path, "reason": f.reason} for f in report.failed],
            "in_sync": report.scanned - len(report.captured) - len(report.skipped) - len(report.failed),
        }

    return await _run(_reconcile)


@mcp.tool()
async def orphan_assets() -> dict[str, Any]:
    """Lists attachments in the vault that no page embeds.

    The mirror image of `check_links`. That one asks whether a page points
    at anything missing; this asks whether anything in the vault is pointed
    at by nothing. Vaults accumulate the second kind quietly -- an image
    pasted into a draft that got rewritten, a diagram whose page was
    deleted -- and nothing else here can see them.

    THIS IS ADVISORY. It reports attachments for which no reference was FOUND,
    not attachments proven unused. Attachments have no version history -- they
    are files, not pages -- so a deletion based on it cannot be undone here.

    NEVER recommend deleting anything from this list. Report the entries as
    candidates for a person to verify, with the caveats below. That is the
    whole intended use.

    `complete: false` means a page could not be fully examined -- unreadable,
    over the scan budget, too large to render, a failed render, a render that
    exhausted the scan-wide transclusion budget, or a page gone from disk
    between the snapshot and its read -- so anything only that page
    references can appear here wrongly; `unscanned` names those pages. `true`
    is necessary and not sufficient -- these survive it:

    - a reference can live in a file this scan never opens: a `.canvas`, a
      `.txt`, a `NOTES.MD` whose suffix case keeps it out of the page listing;
    - a bare frontmatter path such as `banner: /assets/x.png` is not detected;
    - the answer is point-in-time -- a page saved a moment later can start
      using a file already listed here;
    - anything outside this wiki that reads the vault is invisible to it.
    """

    def _orphans() -> dict[str, Any]:
        storage = _storage()
        if not isinstance(storage, LocalFileStorage):
            # Same shape `_as_tool_error` produces: an agent reads the message
            # text, never a status code.
            raise ToolError("Attachments aren't supported by the active storage backend")
        try:
            report = storage.orphaned_assets()
        except WikiStorageError as exc:
            raise _as_tool_error(exc) from exc
        return {
            "orphans": report.orphans,
            "assets": report.assets,
            "scanned": report.scanned,
            "unscanned": report.unscanned,
            "complete": report.complete,
        }

    return await _run(_orphans)


@mcp.tool()
async def ambiguous_targets() -> dict[str, Any]:
    """Lists wikilink spellings that name more than one page.

    NOT broken links -- the opposite, and the distinction matters for what you
    do about it. Every spelling here resolves, every time, to the same page.
    What decides WHICH page is that the path sorting first wins, so
    alphabetical accident settles what the link means.

    Read this before writing a link whose target is a bare name and you are
    not sure the name is unique. If the target appears with `kind: filename`,
    spell the link with enough path to be unambiguous -- `[[folder/Name]]` --
    because the full-path form beats a bare-name match outright. If it appears
    with `kind: alias`, two pages declare that alias and no spelling of the
    alias can separate them: link by filename instead, and tell someone that
    the duplicate declaration is there.

    Empty is the expected answer for a healthy vault, and it is worth checking
    rather than assuming: this wiki had zero of these as of 2026-08-25, which
    is exactly why nothing else would tell you the day that changed.

    Attachments are not included. Their side of the same lookup refuses to
    choose instead of picking one, so an ambiguous attachment shows up as a
    broken embed in `check_links` rather than as a silently wrong file.
    """

    def _ambiguous() -> dict[str, Any]:
        try:
            report = _storage().ambiguous_targets()
        except WikiStorageError as exc:
            raise _as_tool_error(exc) from exc
        return {
            "targets": [
                {
                    "target": t.target,
                    "kind": t.kind,
                    "candidates": t.candidates,
                    "resolves_to": t.resolves_to,
                }
                for t in report.targets
            ],
            "pages": report.pages,
        }

    return await _run(_ambiguous)


@mcp.tool()
async def external_changes() -> dict[str, Any]:
    """Lists pages deleted or renamed OUTSIDE this wiki -- history with no file left.

    `reconcile` walks the pages that exist, so it cannot see this by
    construction: a page removed or renamed in Obsidian leaves a history
    nothing points at, and no other tool here will mention it.

    Renaming outside is worse than deleting outside, which is why the two
    verdicts are separate. A rename leaves the old history orphaned AND
    starts a fresh chain at the new path AND leaves every backlink naming
    the dead one -- so `check_links` will report a perfectly intact wiki as
    broken, and this is the tool that explains why.

    THIS IS ADVISORY. `verdict` is a guess made from content, never something
    observed:

    - `deleted` -- no live page holds this content.
    - `renamed` -- exactly one live page does, and it looks newly arrived.
      `moved_to` names it.
    - `unclear` -- more than one candidate, or one that could not be claimed
      responsibly. `reason` says which.

    Read `reason` before repeating any of this. Do NOT fix anything on your
    own initiative: report the entries to a person. `move_page` on the wrong
    pair is not undoable by re-running this.

    If asked to act, neither verdict is a single tool call from here, and
    the steps are not interchangeable:

    1. `deleted` -- needs `DELETE /pages/{path}` over HTTP with no `If-Match`
       header, which records the tombstone and removes nothing. There is no
       delete on this surface, so this one needs a person at a terminal.
       Do not offer `write_page` as a substitute: writing the page back
       re-creates the file this is supposed to be finishing off.
    2. `renamed` -- the file has to be renamed BACK to `path` outside the
       wiki first (in Obsidian, or in a file manager), because `move_page`
       needs a live file at `path` and there is none -- calling it now fails
       with "page not found", and that is not a transient error to retry.
       Once the file is back, `move_page(path, moved_to, rewrite_links=True)`
       carries the history over and repairs the backlinks. If the
       destination already collected an `(external edit)` capture commit,
       `move_page` refuses it as an occupied destination, and clearing that
       means deleting one `.srcs` by hand -- a person's job, and not
       something to work around by moving to some other name.

    `complete: false` means some live page could not be read, so it could not
    be matched -- which biases toward `deleted`: a history that really was a
    rename of that page is reported here as a deletion. `unscanned` names them.

    Pages deleted or moved THROUGH the wiki never appear here. Those leave a
    tombstone that says what happened, and are not external changes.
    """

    def _external() -> dict[str, Any]:
        storage = _storage()
        if not isinstance(storage, LocalFileStorage):
            raise ToolError("External-change detection needs a filesystem history mirror")
        try:
            report = storage.external_changes()
        except WikiStorageError as exc:
            raise _as_tool_error(exc) from exc
        return {
            "changes": [
                {
                    "path": change.path,
                    "version": change.version,
                    "author": change.author,
                    "date": change.date,
                    "verdict": change.verdict,
                    "moved_to": change.moved_to,
                    "reason": change.reason,
                }
                for change in report.changes
            ],
            "scanned": report.scanned,
            "unscanned": report.unscanned,
            "complete": report.complete,
        }

    return await _run(_external)


@mcp.tool()
async def check_links(content: str, path: str = "") -> dict[str, Any]:
    """Dry run: reports which `[[wikilinks]]` in `content` resolve to nothing.

    Call this before `create_page`/`update_page`. Neither write tool
    rejects unresolved links -- a page full of red links is still a valid
    document, and sometimes a deliberate one (a link to a page you are
    about to write next) -- so this is the only thing that will tell you.

    `path` is the page the content is destined for, so a self-link
    resolves. Pass it when editing an existing page.

    `unresolved_assets` is a SEPARATE list for attachment embeds
    (`![[diagram.png]]`) that name no file in the vault. Do not try to fix
    those by creating a page -- there is no `diagram.png.md` to write, the
    file itself is missing or the name is ambiguous. Worth checking even
    when you did not touch any image: you cannot see the rendered page, and
    a browser draws a broken image without complaining to anyone.
    """

    def _check() -> dict[str, Any]:
        storage = _storage()
        unresolved = storage.unresolved_links(content, path)
        unresolved_assets = storage.unresolved_assets(content)
        return {
            "unresolved": unresolved,
            "unresolved_assets": unresolved_assets,
            "ok": not unresolved and not unresolved_assets,
        }

    return await _run(_check)


@mcp.tool()
async def create_page(path: str, content: str, author: str, message: str = "") -> dict[str, Any]:
    """Creates a page that does not exist yet.

    Fails if the page already exists, rather than overwriting it -- use
    `read_page` then `update_page` for that. There is deliberately no tool
    on this surface that writes unconditionally.

    `author` is recorded permanently in the page's history and shown on
    every history/recent-changes screen. Use the name of the person you
    are acting for, not your own model name.
    """

    def _create() -> dict[str, Any]:
        # See `_checked_author`/`_checked_free_text`: the same rules the
        # HTTP write surface applies to these exact three values, restated
        # here because storage validates only `path` and this surface takes
        # its arguments from a model.
        checked_author = _checked_author(author)
        checked_content = _checked_free_text(content, field="content")
        checked_message = _checked_free_text(message, field="message", max_bytes=_MAX_MESSAGE_BYTES)
        try:
            page = _storage().write_page(
                path,
                checked_content,
                author=checked_author,
                message=checked_message,
                # `*`, i.e. "this page must NOT currently exist" (RFC 7232
                # §3.2). The create/update split on this surface is
                # entirely this one argument -- without it, a `create_page`
                # aimed at a path that already has content silently
                # replaces it.
                if_none_match="*",
            )
        except WikiStorageError as exc:
            raise _as_tool_error(exc) from exc
        return {"path": page.path, "version": page.version, "created": page.created}

    return await _run(_create)


@mcp.tool()
async def update_page(path: str, content: str, base_version: str, author: str, message: str = "") -> dict[str, Any]:
    """Replaces an existing page's content.

    `base_version` is the `version` from the `read_page` this edit is based
    on. If the page has moved on since -- someone else edited it, or you
    are working from a stale read -- the write is REJECTED rather than
    applied on top. Re-read, re-apply your change to the current content,
    and call again. Do not retry with a version you invented; there is no
    way to force the write past this check from here, by design.

    Sending content identical to what is stored creates no new version.
    """

    def _update() -> dict[str, Any]:
        # `"*"` refused here, not in storage -- found auditing this in
        # round 47, widened to every comma spelling in round 48, and moved
        # into `_checked_if_match` in round 50 when `move_page` turned out
        # to have the same argument, the same consumer and no check at all.
        # The whole argument, and why this belongs in the adapter rather
        # than in `write_page`, now lives in that helper's docstring.
        checked = _checked_if_match(base_version)
        # Same three checks `create_page` applies -- see `_checked_author`.
        checked_author = _checked_author(author)
        checked_content = _checked_free_text(content, field="content")
        checked_message = _checked_free_text(message, field="message", max_bytes=_MAX_MESSAGE_BYTES)
        try:
            page = _storage().write_page(
                path,
                checked_content,
                author=checked_author,
                message=checked_message,
                # Required, never defaulted to None: an omitted If-Match is
                # a last-write-wins overwrite, which is precisely the thing
                # this surface refuses to make reachable. A caller who
                # genuinely wants that can use the HTTP API and own the
                # decision explicitly.
                if_match=checked,
            )
        except WikiStorageError as exc:
            raise _as_tool_error(exc) from exc
        return {"path": page.path, "version": page.version, "created": page.created}

    return await _run(_update)


class BearerTokenMiddleware:
    """Pure-ASGI shared-token gate for the mounted MCP app.

    A static token, not the SDK's OAuth `TokenVerifier`: this is one
    internal deployment behind the company network, and the identity that
    matters for the wiki is already carried per-write as `author` (the same
    trust model the HTTP API's `X-Wiki-Author` header has -- GPC-188).
    What this actually buys is that the write surface isn't reachable by
    anything that merely found the port.

    ASGI-level rather than a FastAPI dependency because the MCP app is
    `Mount`ed as an opaque sub-application -- FastAPI's DI never runs for
    anything inside it.

    Compared as BYTES, never as decoded text -- round 51. This used to
    `.decode("latin-1")` the wire value (correct per the ASGI/HTTP header
    grammar) and compare the result against `f"Bearer {self.token}"`,
    whose non-ASCII characters were then re-encoded as UTF-8. The two
    encodings disagree, and for a token whose codepoints are all above
    U+00FF -- a Korean or CJK passphrase, which for this deployment is the
    ordinary case -- the comparison was UNSATISFIABLE: `latin-1` decoding
    can only produce U+0000..U+00FF, so no byte sequence any client could
    put on the wire would ever match. `WIKI_MCP_TOKEN=비밀번호` mounted the
    endpoint, passed `Settings._reject_blank_mcp_token`, answered
    `/health` 200 and then 401'd the correct token forever, with nothing
    in the startup output or the 401 body distinguishing "your token is
    wrong" from "this token can never be right". Encoding the EXPECTED
    value as UTF-8 and comparing it to the raw bytes fixes that case. An
    ASCII token, which is what `openssl rand -hex 32` produces and what the
    README recommends, is byte-identical under both encodings and is
    unaffected either way.

    Round 51 justified the choice of UTF-8 with two claims and round 52
    measured both of them false, so they are corrected here rather than
    left as the reason a future round trusts.

    "UTF-8 is what every mainstream client puts on the wire for a non-ASCII
    header": no. CPython's own `http.client.HTTPConnection.putheader`
    encodes a `str` header value as LATIN-1 (`values[i] =
    one_value.encode('latin-1')`, verified against the installed stdlib),
    and that is what `requests` and `urllib3` sit on. `curl` puts the raw
    UTF-8 bytes. Both are mainstream and they disagree.

    "the official `mcp` client's httpx2 refuses to build a latin-1 one at
    all": httpx refuses to build ANY non-ASCII header value --
    `httpx.Headers({"authorization": "Bearer café"})` raises
    `UnicodeEncodeError: 'ascii' codec ...`, client-side, before a request
    is sent. So a non-ASCII token does not work with the official client
    under EITHER encoding, and a reader of the old sentence would conclude
    a Korean token now does.

    What follows is a band this change moved and round 51's commit message
    did not mention. For codepoints above U+00FF the old comparison was
    unsatisfiable, so nothing could regress. For U+0080-U+00FF -- `café`,
    `Müller2024` -- the old code MATCHED a latin-1 sender and the new code
    does not; it matches a UTF-8 sender instead. Verified A/B against the
    parent commit: `café` over the latin-1 wire went 200 -> 401, and over
    the UTF-8 wire 401 -> 200. Not a weakening (both spellings derive from
    the same secret, and only one is ever accepted), but a swap of which
    client can authenticate, and the reason the README's ASCII
    recommendation is the one to follow.
    """

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self.token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        presented = _first_header_value(scope, b"authorization")
        expected = b"Bearer " + self.token.encode("utf-8")
        # `secrets.compare_digest`, not `==`: the comparison is against a
        # value an unauthenticated caller controls and can send repeatedly,
        # which is the exact shape a timing side channel needs.
        if not _tokens_equal(presented, expected):
            await _send_401(send)
            return
        await self.app(scope, receive, send)


def _first_header_value(scope: Scope, name: bytes) -> bytes:
    """The FIRST `name` header in the ASGI scope, raw, or `b""`.

    `dict(scope["headers"])`, which this replaced in round 51, collapses a
    repeated field to its LAST occurrence. Nothing else in this process
    resolves a header that way: Starlette's `Headers.get` -- what the
    mounted SDK app and every FastAPI route here use -- returns the FIRST,
    and `routers/pages.py` deliberately joins repeated `If-Match` lines
    rather than picking one at all. So the one gate in front of the write
    surface answered a request differently from the app behind it: two
    `Authorization` lines, `Bearer <good>` then `Bearer <bad>`, were a
    401, and the same two bytes in the opposite order a 200.

    Not a demonstrated hole in this deployment -- nothing in front of the
    gate appends an `Authorization` header, and a caller who can inject a
    second one can inject the first. It is fixed as a divergence: a
    front-end proxy that appends rather than replaces the header (an
    ordinary misconfiguration) must not be able to flip the gate's answer
    by which side of the client's own line its addition lands on, and the
    gate must read the same credential the SDK's own middleware behind it
    would.
    """
    for key, value in scope.get("headers") or ():
        if key.lower() == name:
            return value
    return b""


def _tokens_equal(presented: bytes, expected: bytes) -> bool:
    import secrets

    return secrets.compare_digest(presented, expected)


async def _send_401(send: Send) -> None:
    body = b'{"detail":"missing or invalid bearer token"}'
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"www-authenticate", b"Bearer"),
            ],
        },
    )
    await send({"type": "http.response.body", "body": body})
