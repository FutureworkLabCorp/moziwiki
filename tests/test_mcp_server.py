"""Tests for the MCP surface (wiki_api/mcp_server.py).

Tools are exercised by calling them directly rather than over a live
streamable-HTTP session: `@mcp.tool()` returns the function unchanged, so a
direct call runs the exact code an MCP client reaches, without standing up
a server and a client per test. The wiring those tests would additionally
cover -- that the app mounts, that a real client can initialize and list
tools -- is verified separately below at the ASGI level for the auth gate,
and by the module-level import assertion that every tool is registered.

`asyncio.run(...)` inside a sync test, not `@pytest.mark.asyncio`: same
pattern test_routing.py already uses, and it keeps these independent of
pytest-asyncio's mode configuration.
"""

import asyncio
import contextlib
from collections.abc import Iterator
from pathlib import Path

import httpx2
import pytest
from fastapi import FastAPI
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from starlette.testclient import TestClient

from wiki_api.config import get_settings
from wiki_api.dependencies import _local_storage
from wiki_api.main import mcp_session_manager, mount_mcp
from wiki_api.mcp_server import (
    BearerTokenMiddleware,
    ambiguous_targets,
    check_links,
    create_page,
    external_changes,
    get_backlinks,
    get_recent_changes,
    list_pages,
    mcp,
    move_page,
    orphan_assets,
    read_page,
    reconcile,
    search_wiki,
    update_page,
)
from wiki_api.mcp_server import _storage as mcp_storage


@pytest.fixture
def wiki(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Points the MCP tools at an isolated storage root.

    Env vars + cache clears, not `app.dependency_overrides`: MCP tools are
    not FastAPI routes, so FastAPI's DI never runs for them -- they resolve
    storage through `get_settings()`/`_local_storage()` themselves (see
    `mcp_server._storage`). Overriding the dependency would silently do
    nothing here.
    """
    root = tmp_path / "wiki"
    monkeypatch.setenv("WIKI_ROOT", str(root))
    get_settings.cache_clear()
    _local_storage.cache_clear()
    try:
        yield root
    finally:
        get_settings.cache_clear()
        _local_storage.cache_clear()


#: The shared secret these tests mount with -- stated once rather than
#: repeated at every call site.
TOKEN = "s3cret"


def run(coro) -> dict:
    return asyncio.run(coro)


# --- the structural guarantee: no unconditional write on this surface ----


#: Every tool this surface exposes, classified by how it satisfies the
#: no-unconditional-write rule (AGENTS.md, "No unconditional write on the MCP
#: surface"). Exhaustive on purpose -- found auditing this in round 47, the
#: guard below used to pick its candidates out by name (`"page" in name`) plus
#: four hand-written exceptions, so a write tool named anything else
#: (`apply_rename`, `import_vault`) landed in neither set and nothing in the
#: suite reacted to it. AGENTS.md states the guarantee unconditionally -- "a
#: test that fails if a new write tool appears without being classified" --
#: and only an inventory delivers that: an unlisted tool of ANY name fails the
#: equality assertion below before any per-class check runs. The classes
#: themselves are the argument for why each tool cannot silently discard an
#: edit; adding a name here is meant to require making that argument.
TOOL_CLASSES = {
    # Writes, and must be told the version it is editing against (If-Match).
    "update_page": "write-if-match",
    # Writes, create-only (If-None-Match: *): it must not accept a version at
    # all, which would imply an update path.
    "create_page": "write-create-only",
    # Writes, and takes `base_version` OPTIONALLY rather than requiring it --
    # classified rather than left to read as an oversight. It cannot discard
    # anyone's work, which is the failure this rule exists to prevent: it
    # refuses rather than overwrites when the destination is taken, and an
    # unrecorded edit at the source is captured before the move rather than
    # lost. The optional precondition is for a different question -- whether
    # the rename still makes sense given what the page currently says -- not
    # for lost updates.
    "move_page": "write-optional-if-match",
    # Writes, and is exempt from the precondition rule rather than violating
    # it: the only thing it ever commits is content that is ALREADY the live
    # file, so there is no version a caller could be stale about and nothing
    # it can overwrite. Taking no arguments at all is what that exemption
    # looks like from the outside -- if it ever grows one, the assertion
    # below is the thing that stops it.
    "reconcile": "write-nothing-to-clobber",
    # Read-only, and pinned as argument-free with a sharper motive than the
    # rest: SPEC section 9.7's next step for `external_changes` is APPLYING
    # its verdicts, which is a write (a tombstone for a delete, `move_page`
    # for a rename) that would need somewhere to say which change to apply.
    # Taking no arguments is what read-only looks like from the outside; if
    # one of these grows an argument, this is the assertion that should stop
    # it long enough to be reclassified.
    "external_changes": "read-only-argument-free",
    "ambiguous_targets": "read-only-argument-free",
    "orphan_assets": "read-only-argument-free",
    # Read-only, and legitimately parameterised.
    "search_wiki": "read-only",
    "read_page": "read-only",
    "list_pages": "read-only",
    "get_backlinks": "read-only",
    "get_recent_changes": "read-only",
    "check_links": "read-only",
}


def test_tool_surface_exposes_no_unconditional_write():
    """The point of the create/update split. If a tool ever appears here
    that writes without either `base_version` (If-Match) or create-only
    semantics, an agent working from a stale read can silently overwrite a
    concurrent edit -- the failure this whole surface is shaped to prevent.
    A new tool of any name makes this test fail until it's classified."""
    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    assert set(tools) == set(TOOL_CLASSES), (
        "the tool surface changed: classify every tool in TOOL_CLASSES (say how it cannot "
        "discard a concurrent edit) before shipping it"
    )

    for name, kind in TOOL_CLASSES.items():
        schema = tools[name].input_schema
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        if kind == "write-if-match":
            assert "base_version" in required, name
        elif kind == "write-create-only":
            assert "base_version" not in properties, name
        elif kind == "write-optional-if-match":
            assert "base_version" in properties, name
            assert "base_version" not in required, name
        elif kind in ("write-nothing-to-clobber", "read-only-argument-free"):
            assert properties == {}, name
        else:
            assert kind == "read-only", f"{name}: unknown class {kind!r}"


def test_every_tool_is_documented():
    """Tool descriptions are how the writing conventions actually reach an
    agent (see the module docstring) -- an undocumented tool is a tool the
    model has to guess the contract of."""
    for tool in asyncio.run(mcp.list_tools()):
        assert tool.description, f"{tool.name} has no description"


def test_storage_is_the_same_instance_the_http_routes_use(wiki: Path):
    """The per-page lock table lives on the storage INSTANCE, so a second
    instance would mean an MCP write and an HTTP write to the same page
    don't exclude each other. Pins that `_storage()` goes through the same
    memoized factory `get_storage()` does."""
    settings = get_settings()
    assert mcp_storage() is _local_storage(str(settings.root), settings.history_dirname)


# --- writes ---------------------------------------------------------------


def test_create_page_creates_and_reports_the_new_version(wiki: Path):
    result = run(create_page(path="Alpha.md", content="# Alpha\n", author="mingi"))
    assert result == {"path": "Alpha.md", "version": "1.0", "created": True}


def test_create_page_refuses_to_overwrite_an_existing_page(wiki: Path):
    run(create_page(path="Alpha.md", content="original\n", author="mingi"))

    with pytest.raises(RuntimeError, match="PageConflictError"):
        run(create_page(path="Alpha.md", content="clobbered\n", author="someone-else"))

    assert run(read_page(path="Alpha.md"))["content"] == "original\n"


def test_update_page_applies_when_base_version_is_current(wiki: Path):
    run(create_page(path="Alpha.md", content="v1\n", author="mingi"))
    base = run(read_page(path="Alpha.md"))["version"]

    result = run(update_page(path="Alpha.md", content="v2\n", base_version=base, author="mingi"))

    assert result["version"] == "1.1"
    assert run(read_page(path="Alpha.md"))["content"] == "v2\n"


def test_update_page_rejects_a_stale_base_version(wiki: Path):
    """The concurrent-edit case: two agents read 1.0, both edit, the second
    write must fail rather than discard the first."""
    run(create_page(path="Alpha.md", content="v1\n", author="alice"))
    stale = run(read_page(path="Alpha.md"))["version"]
    run(update_page(path="Alpha.md", content="alice's edit\n", base_version=stale, author="alice"))

    with pytest.raises(RuntimeError, match="PageConflictError"):
        run(update_page(path="Alpha.md", content="bob's edit\n", base_version=stale, author="bob"))

    assert run(read_page(path="Alpha.md"))["content"] == "alice's edit\n"


def test_update_page_with_unchanged_content_creates_no_version(wiki: Path):
    """The no-op guard (storage/local.py), reached through this surface --
    the read-decide-write agent loop this whole layer exists for is exactly
    what produces these."""
    run(create_page(path="Alpha.md", content="same\n", author="mingi"))

    result = run(update_page(path="Alpha.md", content="same\n", base_version="1.0", author="mingi"))

    assert result["version"] == "1.0"


def test_read_page_version_round_trips_into_update_page(wiki: Path):
    """The documented workflow, start to finish: whatever `read_page`
    reports must be directly usable as `update_page`'s `base_version`. If
    these two ever disagree on format, every edit fails as a conflict."""
    run(create_page(path="Alpha.md", content="v1\n", author="mingi"))
    for expected in ("1.1", "1.2", "1.3"):
        page = run(read_page(path="Alpha.md"))
        result = run(
            update_page(
                path="Alpha.md",
                content=f"content for {expected}\n",
                base_version=page["version"],
                author="mingi",
            ),
        )
        assert result["version"] == expected


def test_read_page_of_a_missing_page_reports_why(wiki: Path):
    with pytest.raises(RuntimeError, match="PageNotFoundError"):
        run(read_page(path="Nope.md"))


# --- orphan_assets --------------------------------------------------------


def test_orphan_assets_tool_reports_unused_attachments(wiki: Path):
    (wiki / "attachments").mkdir(parents=True, exist_ok=True)
    (wiki / "attachments" / "used.png").write_bytes(b"x")
    (wiki / "attachments" / "lonely.png").write_bytes(b"x")
    run(create_page(path="Doc.md", content="![[used.png]]\n", author="mingi"))

    result = run(orphan_assets())

    assert result["orphans"] == ["attachments/lonely.png"]
    assert result["complete"] is True


# --- ambiguous_targets ----------------------------------------------------


def test_ambiguous_targets_tool_tells_an_agent_which_bare_names_are_unsafe(wiki: Path):
    """An agent writes links by bare name, which is this wiki's house style --
    so it is the caller most likely to produce a link that resolves to the
    wrong page without anything looking wrong."""
    run(create_page(path="linkbrain/Overview.md", content="a\n", author="mingi"))
    run(create_page(path="archive/Overview.md", content="b\n", author="mingi"))

    result = run(ambiguous_targets())

    assert result["targets"] == [
        {
            "target": "Overview.md",
            "kind": "filename",
            "candidates": ["archive/Overview.md", "linkbrain/Overview.md"],
            "resolves_to": "archive/Overview.md",
        }
    ]


def test_ambiguous_targets_tool_is_empty_on_a_vault_with_unique_names(wiki: Path):
    run(create_page(path="Only.md", content="a\n", author="mingi"))

    assert run(ambiguous_targets()) == {"targets": [], "pages": 1}


# --- external_changes -----------------------------------------------------


def test_external_changes_tool_tells_a_rename_from_a_delete(wiki: Path):
    """The agent-facing half of the G3 surface. Without it an agent could not
    see the one thing that makes `check_links` lie -- a page renamed in
    Obsidian leaves every link to it dead while the page itself is fine."""
    run(create_page(path="Gone.md", content="first unique body\n", author="mingi"))
    run(create_page(path="Old.md", content="second unique body\n", author="mingi"))
    (wiki / "Gone.md").unlink()
    (wiki / "Old.md").rename(wiki / "New.md")

    result = run(external_changes())

    verdicts = {c["path"]: (c["verdict"], c["moved_to"]) for c in result["changes"]}
    assert verdicts == {"Gone.md": ("deleted", None), "Old.md": ("renamed", "New.md")}
    assert result["complete"] is True
    assert all(c["reason"] for c in result["changes"])


def test_external_changes_tool_is_silent_when_nothing_happened_outside(wiki: Path):
    run(create_page(path="Doc.md", content="body\n", author="mingi"))

    assert run(external_changes()) == {"changes": [], "scanned": 0, "unscanned": [], "complete": True}


def test_external_changes_tool_refuses_a_backend_without_a_history_mirror(wiki: Path, monkeypatch):
    """An agent reads the message text, never a status code -- so the refusal
    has to say what is wrong rather than return an empty, reassuring report."""
    from unittest.mock import MagicMock

    from wiki_api import mcp_server
    from wiki_api.storage.base import WikiStorage

    monkeypatch.setattr(mcp_server, "_storage", lambda: MagicMock(spec=WikiStorage))

    with pytest.raises(RuntimeError, match="history mirror"):
        run(external_changes())


def test_external_changes_tool_maps_a_storage_error_to_a_tool_error(wiki: Path, monkeypatch):
    """Storage failures reach an agent as the tool's own error, not as an
    unhandled exception -- the same mapping every other tool here makes."""
    from wiki_api.storage.exceptions import StorageAccessError
    from wiki_api.storage.local import LocalFileStorage

    def boom(self):
        raise StorageAccessError("wiki_data")

    monkeypatch.setattr(LocalFileStorage, "external_changes", boom)

    # Matched on the mapped message rather than on the path that used to be
    # in it: `StorageAccessError` deliberately keeps its path off the wire now
    # (the 500 body is unauthenticated), so a test keyed to the path would be
    # asserting the disclosure.
    with pytest.raises(Exception, match="see server logs"):
        run(external_changes())


# --- check_links ----------------------------------------------------------


def test_check_links_reports_only_the_unresolved_targets(wiki: Path):
    run(create_page(path="Beta.md", content="b\n", author="mingi"))

    result = run(check_links(content="See [[Beta.md]] and [[Ghost.md]].\n"))

    assert result == {"unresolved": ["Ghost.md"], "unresolved_assets": [], "ok": False}


def test_check_links_ignores_same_document_anchors(wiki: Path):
    """`[[#Heading]]` has no target page -- it's not a link between two
    pages at all. Reporting it as unresolved would make the tool cry wolf
    on every page that cites its own sections, which is most of them."""
    result = run(check_links(content="Jump to [[#Overview]] or [[#^block-id]].\n"))

    assert result == {"unresolved": [], "unresolved_assets": [], "ok": True}


def test_check_links_resolves_a_link_to_the_page_being_written(wiki: Path):
    """A page linking to itself by name resolves -- but only if `path` says
    which page the content is for. Without it, a self-link on a page that
    doesn't exist yet reads as broken."""
    content = "This is [[Alpha.md]] linking to itself.\n"

    assert run(check_links(content=content, path="Alpha.md"))["ok"] is True
    assert run(check_links(content=content))["unresolved"] == ["Alpha.md"]


def test_check_links_normalizes_missing_targets_and_deduplicates(wiki: Path):
    """`[[Ghost]]` and `[[Ghost.md]]` are the same missing page everywhere
    else in this app (see GraphEdge's docstring), so they must collapse to
    one entry rather than reading as two separate problems."""
    result = run(check_links(content="[[Ghost]] then [[Ghost.md]] then [[Ghost]] again.\n"))

    assert result["unresolved"] == ["Ghost.md"]


def test_check_links_reports_a_broken_attachment_on_its_own_list(wiki: Path):
    """An agent cannot see the rendered page, so this tool is the only thing
    that will tell it an image is broken. Keeping the attachment on its own
    list is what stops it from "fixing" the problem by creating a page named
    after the image."""
    (wiki / "attachments").mkdir(parents=True, exist_ok=True)
    (wiki / "attachments" / "diagram.png").write_bytes(b"png")

    result = run(check_links(content="![[diagram.png]] and ![[gone.png]]\n"))

    assert result == {"unresolved": [], "unresolved_assets": ["gone.png"], "ok": False}


def test_check_links_does_not_write_anything(wiki: Path):
    """It's a dry run. Pinning this because the obvious next 'improvement'
    is to have it fix links itself."""
    run(check_links(content="[[Ghost.md]]\n", path="New.md"))

    with pytest.raises(RuntimeError, match="PageNotFoundError"):
        run(read_page(path="New.md"))


# --- search ---------------------------------------------------------------


def test_search_wiki_matches_body_and_path(wiki: Path):
    run(create_page(path="Architecture.md", content="# Arch\n\nThe scheduler runs nightly.\n", author="m"))
    run(create_page(path="Scheduler.md", content="# Scheduler\n\nUnrelated body.\n", author="m"))

    by_body = run(search_wiki(query="nightly"))
    assert [h["path"] for h in by_body["hits"]] == ["Architecture.md"]
    assert by_body["hits"][0]["lines"] == ["The scheduler runs nightly."]

    by_path = run(search_wiki(query="scheduler"))
    assert sorted(h["path"] for h in by_path["hits"]) == ["Architecture.md", "Scheduler.md"]


@pytest.mark.parametrize("query", ["distributed tracing", "DISTRIBUTED TRACING", "DiStRiBuTeD tracing"])
def test_search_wiki_is_case_insensitive(wiki: Path, query: str):
    run(create_page(path="Alpha.md", content="Distributed Tracing\n", author="m"))

    assert [h["path"] for h in run(search_wiki(query=query))["hits"]] == ["Alpha.md"]


def test_search_wiki_reports_truncation(wiki: Path):
    for i in range(5):
        run(create_page(path=f"page{i}.md", content="needle\n", author="m"))

    result = run(search_wiki(query="needle", limit=3))

    assert len(result["hits"]) == 3
    assert result["truncated"] is True


def test_search_wiki_rejects_an_empty_query(wiki: Path):
    """Without this an empty query matches every page -- an accidental
    whole-corpus dump into the agent's context."""
    with pytest.raises(RuntimeError, match="must not be empty"):
        run(search_wiki(query="   "))


def test_search_wiki_does_not_call_an_exactly_full_result_set_truncated(wiki: Path):
    """`truncated` used to be `len(hits) >= limit`, which cannot tell
    "there are more" from "there are exactly this many" -- so a search
    that found precisely `limit` pages, with nothing after them, reported
    as truncated. An agent reading that goes looking for a page that does
    not exist. Fetching one more than asked and trimming back is what
    makes the flag answer the question it claims to."""
    for i in range(3):
        run(create_page(path=f"page{i}.md", content="needle\n", author="m"))

    result = run(search_wiki(query="needle", limit=3))

    assert len(result["hits"]) == 3
    assert result["truncated"] is False


def test_search_wiki_pays_for_the_extra_hit_in_pages_read_not_in_one_page_read(wiki: Path):
    """Pins the COST of the `limit + 1` above, corrected in round 49.

    The comment beside it used to say "`search()` stops scanning as soon as
    it has enough, so asking for one extra costs one extra page read at
    most". `WikiStorage.search` breaks on `len(hits) >= limit` -- at the Nth
    MATCH, not after N reads -- so asking for one more hit that does not
    exist reads the whole rest of the vault. Asserted rather than described,
    because a cost sentence nothing measures is the kind that rotted here.

    Both halves are asserted: the extra read really is the whole vault, and
    the HTTP-shaped call at the same limit really does stop at the third
    match -- otherwise "confirmed" could mean the counting hook was broken."""
    from wiki_api.storage.local import LocalFileStorage  # noqa: PLC0415

    for i in range(30):
        run(create_page(path=f"page{i:02d}.md", content="needle\n" if i < 3 else "filler\n", author="m"))

    reads: list[str] = []
    real_read_page = LocalFileStorage.read_page

    def counting_read_page(self, *args, **kwargs):
        reads.append(args[0] if args else kwargs["path"])
        return real_read_page(self, *args, **kwargs)

    storage = mcp_storage()
    try:
        LocalFileStorage.read_page = counting_read_page
        reads.clear()
        result = run(search_wiki(query="needle", limit=3))
        via_tool = len(reads)
        reads.clear()
        storage.search("needle", limit=3)
        via_http_shape = len(reads)
    finally:
        LocalFileStorage.read_page = real_read_page

    assert len(result["hits"]) == 3
    assert result["truncated"] is False
    assert via_http_shape == 3, "search() stops at the 3rd MATCH"
    assert via_tool == 30, "the +1 hit that does not exist costs the whole rest of the vault"


@pytest.mark.parametrize("limit", [0, -1, -20])
def test_search_wiki_rejects_a_non_positive_limit(wiki: Path, limit: int):
    """A non-positive limit is silently MEANINGFUL to the storage call
    (`search()` exits before reading a single page), so this used to
    return `hits: []` for a query that matches -- and an agent reads an
    empty hit list as "nothing in this wiki matches" and writes the
    duplicate page the whole surface exists to prevent. A silently wrong
    answer is the one shape a model cannot recover from; an explicit
    error is one it can."""
    run(create_page(path="Alpha.md", content="needle\n", author="m"))

    with pytest.raises(RuntimeError, match="at least 1"):
        run(search_wiki(query="needle", limit=limit))


def test_search_wiki_rejects_a_limit_over_the_maximum(wiki: Path):
    """Mirrors the HTTP surface's own `Query(ge=1, le=200)`. The bound has
    to be restated here because this surface gets its arguments from a
    model, and nothing between the model and the storage call validates
    them."""
    with pytest.raises(RuntimeError, match="at most 200"):
        run(search_wiki(query="needle", limit=201))


def test_search_wiki_accepts_the_maximum_itself(wiki: Path):
    """Guard for the bound above being exclusive by accident."""
    run(create_page(path="Alpha.md", content="needle\n", author="m"))

    assert [h["path"] for h in run(search_wiki(query="needle", limit=200))["hits"]] == ["Alpha.md"]


@pytest.mark.parametrize("limit", [0, -1])
def test_get_recent_changes_rejects_a_non_positive_limit(wiki: Path, limit: int):
    """Same failure as search's, through a plain slice: `[:0]` is "nothing"
    and `[:-1]` is "everything except the oldest entry" -- both silently
    meaningful, neither what a caller passing them could mean."""
    run(create_page(path="Alpha.md", content="x\n", author="m"))

    with pytest.raises(RuntimeError, match="at least 1"):
        run(get_recent_changes(limit=limit))


def test_get_recent_changes_has_no_upper_bound(wiki: Path):
    """Deliberately unlike `search_wiki`: the HTTP route for this one
    declares `Query(ge=1)` with no `le`, and this surface mirrors it. A
    large limit here is a bounded read of a wiki the caller already has
    full access to, not an unbounded scan."""
    run(create_page(path="Alpha.md", content="x\n", author="m"))

    assert len(run(get_recent_changes(limit=100_000))["changes"]) == 1


def test_search_wiki_survives_one_unreadable_page(wiki: Path):
    """A wiki-wide scan will eventually meet a page it can't read. Failing
    the whole search over one of them leaves the agent with nothing."""
    run(create_page(path="Good.md", content="needle here\n", author="m"))
    (wiki / "broken.md").write_bytes(b"\xff\xfe needle \x00")

    result = run(search_wiki(query="needle"))

    assert "Good.md" in [h["path"] for h in result["hits"]]


def test_backlinks_are_reported(wiki: Path):
    run(create_page(path="Target.md", content="t\n", author="m"))
    run(create_page(path="Source.md", content="see [[Target.md]]\n", author="m"))

    assert run(get_backlinks(path="Target.md"))["backlinks"] == ["Source.md"]


# --- the auth gate --------------------------------------------------------


async def _ok_app(scope, receive, send) -> None:
    await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
    await send({"type": "http.response.body", "body": b"reached"})


@pytest.fixture
def gated() -> TestClient:
    return TestClient(BearerTokenMiddleware(_ok_app, TOKEN))


def test_request_without_a_token_is_401(gated: TestClient):
    resp = gated.post("/", json={})
    assert resp.status_code == 401
    # RFC 7235: a 401 has to say how to authenticate.
    assert resp.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize(
    "header",
    [
        "Bearer wrong",
        "s3cret",  # right secret, no scheme
        "bearer s3cret",  # scheme is case-sensitive here by construction
        "Bearer s3cret extra",
        "Bearer ",
        "",
    ],
)
def test_malformed_or_wrong_credentials_are_401(gated: TestClient, header: str):
    assert gated.post("/", json={}, headers={"Authorization": header}).status_code == 401


def test_correct_token_reaches_the_wrapped_app(gated: TestClient):
    resp = gated.post("/", json={}, headers={"Authorization": "Bearer s3cret"})
    assert resp.status_code == 200
    assert resp.text == "reached"


def test_mcp_is_not_mounted_without_a_token(client):
    """The secure default (Settings.mcp_token): a deployment that never sets
    a token must not be serving a writable MCP endpoint at all. `client` is
    the ordinary app fixture, built with no WIKI_MCP_TOKEN."""
    assert client.post("/mcp/", json={}).status_code == 404


# --- aliases (docs/SPEC.md §8) --------------------------------------------


def test_check_links_accepts_an_alias_form_link(wiki: Path):
    """Without alias awareness this tool cries wolf: a link written in
    `aliases:` form resolves perfectly well on the page itself, so reporting
    it broken would train an agent to "fix" correct links into a different
    spelling."""
    run(create_page(path="System-Overview.md", content='---\naliases: ["System Overview"]\n---\nx\n', author="m"))

    assert run(check_links(content="Read [[System Overview]].\n")) == {
        "unresolved": [],
        "unresolved_assets": [],
        "ok": True,
    }


def test_check_links_still_flags_a_genuinely_missing_page_alongside_an_alias(wiki: Path):
    run(create_page(path="Real.md", content='---\naliases: ["Alias"]\n---\nx\n', author="m"))

    result = run(check_links(content="[[Alias]] and [[Ghost]].\n"))

    assert result == {"unresolved": ["Ghost.md"], "unresolved_assets": [], "ok": False}


def test_backlinks_tool_sees_alias_links(wiki: Path):
    run(create_page(path="System-Overview.md", content='---\naliases: ["System Overview"]\n---\nx\n', author="m"))
    run(create_page(path="Intro.md", content="Read [[System Overview]].\n", author="m"))

    assert run(get_backlinks(path="System-Overview.md"))["backlinks"] == ["Intro.md"]


# --- end to end: the real mount, driven by a real MCP client -------------
#
# Everything above calls the tool functions directly, which is right for the
# logic but cannot see the layer most likely to break: the mount path, the
# session manager, and the wire protocol. That layer is fragile for a
# specific reason -- this runs on `mcp` 2.0, whose API was reshaped
# (`FastMCP` -> `MCPServer`, `streamablehttp_client` -> `streamable_http_client`,
# `serverInfo` -> `server_info`) shortly before this code was written, and a
# direct function call would keep passing through any of that changing.
#
# Uses `main.mount_mcp` / `main.mcp_session_manager` -- the same two pieces
# `main.py` itself uses -- rather than reproducing the wiring here, so this
# cannot keep passing after that file drifts. In-process over
# `httpx2.ASGITransport`, so it costs no port and no subprocess.


@contextlib.asynccontextmanager
async def _mcp_session(token: str = TOKEN, present: str | None = TOKEN):
    """A live MCP client session against a real, mounted, token-gated app."""
    app = FastAPI()
    mount_mcp(app, token)
    headers = {"Authorization": f"Bearer {present}"} if present is not None else {}
    # `mcp_session_manager()` entered directly rather than through a
    # lifespan-runner dependency: it is exactly the call `main._lifespan`
    # makes, so this shares the definition without adding a package for the
    # sake of one fixture.
    async with mcp_session_manager():
        http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), headers=headers)
        async with streamable_http_client("http://test/mcp/", http_client=http) as (read, write):
            async with ClientSession(read, write) as session:
                yield session


def test_a_real_client_can_initialize_and_list_every_tool(wiki: Path):
    """Pins the mount, the session manager and the handshake together. If
    `mount_mcp` stops matching the SDK -- or the session manager isn't run,
    the trap a mounted sub-app's dead lifespan sets -- this is what fails."""

    async def go():
        async with _mcp_session() as session:
            init = await session.initialize()
            tools = await session.list_tools()
            return init, [t.name for t in tools.tools]

    init, names = asyncio.run(go())

    assert init.server_info.name == "simplercs-wiki"
    assert sorted(names) == sorted(t.name for t in asyncio.run(mcp.list_tools()))


def test_the_writing_conventions_reach_the_client_over_the_wire(wiki: Path):
    """The single thing that justifies this module existing (see its
    docstring): conventions a REST API structurally cannot push. Worth
    pinning that they actually arrive, not just that the string exists."""

    async def go():
        async with _mcp_session() as session:
            return (await session.initialize()).instructions or ""

    instructions = asyncio.run(go())

    assert "check_links" in instructions, "the pre-write link check has to be discoverable"
    assert "search" in instructions, "search-before-writing is the duplicate-page defence"

    # Attachments. An agent that does not know these exist will "fix" a broken
    # image by creating a page named after it -- the exact misreport SPEC §4.8
    # removed, arriving from the other direction.
    assert "unresolved_assets" in instructions, "the separate broken-attachment list must be findable"
    assert "orphan_assets" in instructions, "so must the tool, along with its advisory framing"
    assert "spelled differently" in instructions, (
        "an agent told only to 'qualify it' would loop on an ambiguity qualifying cannot fix"
    )
    assert "ambiguous_targets" in instructions, (
        "an agent writing bare-name links needs to know which names no longer identify one page"
    )
    assert "external_changes" in instructions, (
        "and so must the one surface that explains a check_links result an agent cannot otherwise account for"
    )

    # The resolution rule was WRONG here for months -- it claimed matching was
    # by filename exactly, after path-suffix resolution had already shipped.
    # The claim is pinned against the code by the test below.
    assert "FILENAME, exactly" not in instructions, "path suffixes and aliases resolve too"


def test_the_documented_resolution_ladder_is_the_one_the_code_uses(wiki: Path):
    """The instructions describe three rungs -- filename, then any trailing
    part of the path, then `aliases:`. This exercises each against the real
    resolver, because prose about behaviour drifts from behaviour silently:
    the previous version claimed matching was by filename EXACTLY, which had
    been false since path-suffix resolution shipped, and nothing caught it."""
    from wiki_api import markup  # noqa: PLC0415
    from wiki_api.mcp_server import _storage  # noqa: PLC0415

    storage = _storage()
    run(create_page(path="a/b/Deep.md", content="x\n", author="mingi"))
    run(create_page(path="System-Overview.md", content='---\naliases: ["System Overview"]\n---\nx\n', author="mingi"))

    index = markup.build_target_index(storage.list_page_paths())

    assert markup.resolve_target_path("Deep", index) == "a/b/Deep.md", "by filename"
    assert markup.resolve_target_path("b/Deep", index) == "a/b/Deep.md", "by trailing path"
    assert markup.resolve_target_path("System Overview", index) is None, "not by dash/space equivalence"
    assert markup.resolve_target_path("System Overview", index, storage.alias_index()) == "System-Overview.md", (
        "by declared alias"
    )


def test_the_documented_extension_list_is_the_constant_not_a_copy_of_it(wiki: Path):
    """The instructions spell the embeddable extensions out by hand, which is a
    second copy of a list this repo has already been bitten by keeping in more
    than one place (SPEC section 4.8). Nothing bound the two: adding a format to
    markup.EMBEDDABLE_EXTENSIONS left the suite green and the agent misinformed."""
    import re  # noqa: PLC0415

    from wiki_api import markup  # noqa: PLC0415
    from wiki_api.mcp_server import INSTRUCTIONS  # noqa: PLC0415

    listed = re.search(r"one of: ([a-z0-9\s]+?)\.", INSTRUCTIONS, re.S)
    assert listed, "the instructions must still enumerate the set"
    documented = tuple(f".{e}" for e in listed.group(1).split())

    assert sorted(documented) == sorted(markup.EMBEDDABLE_EXTENSIONS)


def test_the_documented_attachment_rules_are_the_ones_the_tools_apply(wiki: Path):
    """Each assertion here is a sentence the instructions make. They were wrong
    for months once, and wrong again in each of the two commits that tried to
    correct them, every time because the prose was written without running it.

    An agent reads only that block, so a false sentence there is not a
    documentation defect but a behaviour defect."""
    (wiki / "attachments").mkdir(parents=True, exist_ok=True)
    (wiki / "attachments" / "report.pdf").write_bytes(b"%PDF-1.4")
    (wiki / "attachments" / "logo.png").write_bytes(b"x")
    (wiki / "design").mkdir(parents=True, exist_ok=True)
    (wiki / "design" / "logo.png").write_bytes(b"x")

    # A media extension makes an embed an attachment; one outside the set is a PAGE.
    assert run(check_links(content="![[report.pdf]]\n"))["unresolved_assets"] == []
    assert run(check_links(content="![[photo.heic]]\n"))["unresolved"] == ["photo.heic.md"]

    # The bang is what makes it an attachment.
    assert run(check_links(content="[[report.pdf]]\n"))["unresolved"] == ["report.pdf.md"]

    # A name on unresolved_assets is not always a MISSING file -- an ambiguous
    # basename lands there too, and qualifying the path is the answer.
    assert run(check_links(content="![[logo.png]]\n"))["unresolved_assets"] == ["logo.png"]
    assert run(check_links(content="![[design/logo.png]]\n"))["unresolved_assets"] == []

    # check_links inspects ordinary page links as well -- the instruction that
    # it "sees only ![[...]]" is true of ATTACHMENT references only.
    assert run(check_links(content="[[Ghost]]\n"))["unresolved"] == ["Ghost.md"]

    # And among attachment references it really does see only the embed form.
    assert run(check_links(content="![alt](/assets/attachments/nope.png)\n"))["ok"] is True


def test_every_tool_is_listed_in_the_readme(wiki: Path):
    """orphan_assets shipped without being added to the tool list, which is
    where a person looks to find out what this surface offers. Cheap to bind."""
    import re  # noqa: PLC0415

    readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(encoding="utf-8")
    line = next(ln for ln in readme.splitlines() if ln.startswith("툴:"))
    documented = set(re.findall(r"`([a-z_]+)`", line))

    assert documented == {t.name for t in asyncio.run(mcp.list_tools())}


def test_a_full_write_cycle_over_the_wire(wiki: Path):
    """create -> read -> update, through the protocol rather than through
    Python calls, including that a tool's structured result survives the
    round trip (a bare `-> dict` annotation silently produces none)."""

    async def go():
        async with _mcp_session() as session:
            await session.initialize()
            created = await session.call_tool("create_page", {"path": "E2E.md", "content": "v1\n", "author": "m"})
            page = await session.call_tool("read_page", {"path": "E2E.md"})
            updated = await session.call_tool(
                "update_page",
                {"path": "E2E.md", "content": "v2\n", "base_version": "1.0", "author": "m"},
            )
            stale = await session.call_tool(
                "update_page",
                {"path": "E2E.md", "content": "v3\n", "base_version": "1.0", "author": "m"},
            )
            return created, page, updated, stale

    created, page, updated, stale = asyncio.run(go())

    assert created.structured_content == {"path": "E2E.md", "version": "1.0", "created": True}
    assert page.structured_content["content"] == "v1\n"
    assert updated.structured_content["version"] == "1.1"
    # The guarantee this surface exists to make, verified where a client
    # actually experiences it: a stale base_version is an error result, not
    # a silently applied overwrite.
    assert stale.is_error is True
    assert "PageConflictError" in " ".join(getattr(c, "text", "") for c in stale.content)


def test_the_wire_is_closed_without_a_valid_token(wiki: Path):
    """The ASGI gate, exercised through the same mount the real app uses --
    `test_request_without_a_token_is_401` above only covers the middleware
    wrapping a stub."""

    async def probe(headers):
        app = FastAPI()
        mount_mcp(app, TOKEN)
        async with mcp_session_manager():
            client = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://test")
            return (await client.post("/mcp/", json={}, headers=headers)).status_code

    assert asyncio.run(probe({})) == 401
    assert asyncio.run(probe({"Authorization": "Bearer wrong"})) == 401


def test_the_endpoint_answers_on_a_hostname_not_only_on_localhost(wiki: Path):
    """Regression test for a deployment bug this suite caught before it
    shipped: `mcp.streamable_http_app()` left with its default
    `host="127.0.0.1"` auto-enables DNS-rebinding protection scoped to
    `127.0.0.1:*` / `localhost:*` / `[::1]:*`, so a wiki served at
    `wiki.example.internal` answers **421 Misdirected Request** to every
    single MCP request. A smoke test that connects to 127.0.0.1 -- which is
    how this was originally checked -- cannot see it.

    The whole premise of this surface is an internal server reached by
    hostname, so this is the case that has to work by default."""

    async def go():
        async with _mcp_session() as session:  # base URL is http://test/, not localhost
            return (await session.initialize()).server_info.name

    assert asyncio.run(go()) == "simplercs-wiki"


def test_allowed_hosts_can_be_configured_back_on(wiki: Path):
    """Defense in depth is available for anyone who wants it: naming hosts
    re-enables the SDK's check, scoped to those. Verified by the negative --
    a host that ISN'T listed gets 421, which is the only way to prove the
    check is actually running rather than silently off."""

    async def probe(allowed: str) -> int:
        app = FastAPI()
        mount_mcp(app, TOKEN, allowed)
        async with mcp_session_manager():
            http = httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app),
                base_url="http://test",
                headers={"Authorization": f"Bearer {TOKEN}", "Accept": "application/json, text/event-stream"},
            )
            return (await http.post("/mcp/", json={})).status_code

    assert asyncio.run(probe("test")) != 421, "a listed host must be let through"
    assert asyncio.run(probe("wiki.example.internal")) == 421, "an unlisted host must be refused"


def test_the_token_is_checked_before_the_host(wiki: Path):
    """Ordering matters for the reason the default leans on the token: an
    unauthenticated caller must not be able to probe which hosts are
    configured by comparing 401 against 421."""

    async def go() -> int:
        app = FastAPI()
        mount_mcp(app, TOKEN, "wiki.example.internal")
        async with mcp_session_manager():
            http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://test")
            return (await http.post("/mcp/", json={})).status_code

    assert asyncio.run(go()) == 401


# --- reconcile ------------------------------------------------------------


def test_reconcile_tool_captures_an_out_of_band_edit(wiki: Path):
    """The gap capture-on-write leaves: an agent reading this wiki sees the
    file's true content, but until this runs there is no version recording
    the edit, so `get_recent_changes` and the page's history both omit it."""
    run(create_page(path="Notes.md", content="before\n", author="alice"))
    (wiki / "Notes.md").write_text("edited outside the api\n", encoding="utf-8")

    result = run(reconcile())

    assert result["scanned"] == 1
    assert result["in_sync"] == 0
    assert [p["path"] for p in result["captured"]] == ["Notes.md"]
    assert result["captured"][0]["author"] == "(external edit)"


def test_reconcile_tool_does_not_change_page_content(wiki: Path):
    """It writes history, never pages. An agent must be able to run it
    without wondering whether it rewrote anything."""
    run(create_page(path="Notes.md", content="before\n", author="alice"))
    (wiki / "Notes.md").write_text("edited outside the api\n", encoding="utf-8")

    run(reconcile())

    assert (wiki / "Notes.md").read_text(encoding="utf-8") == "edited outside the api\n"
    assert run(read_page(path="Notes.md"))["content"] == "edited outside the api\n"


def test_reconcile_tool_is_safe_to_rerun(wiki: Path):
    run(create_page(path="Notes.md", content="before\n", author="alice"))
    (wiki / "Notes.md").write_text("drifted\n", encoding="utf-8")

    run(reconcile())
    second = run(reconcile())

    assert second["captured"] == []
    assert second["in_sync"] == 1


# --- move_page ------------------------------------------------------------


def test_move_page_tool_keeps_the_history(wiki: Path):
    """The reason this tool exists at all: an agent that instead did
    `create_page` at the new name plus a delete of the old one would
    restart the page's history at 1.0 and strand everything it used to be
    under a name nothing points to."""
    run(create_page(path="Old.md", content="v1\n", author="m"))
    run(update_page(path="Old.md", content="v2\n", base_version="1.0", author="m"))

    result = run(move_page(path="Old.md", new_path="docs/New.md", author="m"))

    assert result["path"] == "docs/New.md"
    assert result["version"] == "1.1"
    assert run(read_page(path="docs/New.md"))["content"] == "v2\n"


def test_move_page_tool_reports_backlinks_and_leaves_them_alone_by_default(wiki: Path):
    run(create_page(path="Old.md", content="x\n", author="m"))
    run(create_page(path="Hub.md", content="See [[Old]].\n", author="m"))

    result = run(move_page(path="Old.md", new_path="New.md", author="m"))

    assert result["backlinks"] == ["Hub.md"]
    assert result["rewritten"] == []
    assert run(read_page(path="Hub.md"))["content"] == "See [[Old]].\n"


def test_move_page_tool_rewrites_backlinks_when_asked(wiki: Path):
    run(create_page(path="Old.md", content="x\n", author="m"))
    run(create_page(path="Hub.md", content="See [[Old]].\n", author="m"))

    result = run(move_page(path="Old.md", new_path="New.md", author="m", rewrite_links=True))

    assert result["rewritten"] == ["Hub.md"]
    assert run(read_page(path="Hub.md"))["content"] == "See [[New]].\n"


def test_move_page_tool_refuses_a_taken_destination(wiki: Path):
    run(create_page(path="Old.md", content="a\n", author="m"))
    run(create_page(path="Taken.md", content="b\n", author="m"))

    with pytest.raises(RuntimeError, match="DestinationExistsError"):
        run(move_page(path="Old.md", new_path="Taken.md", author="m"))

    assert run(read_page(path="Taken.md"))["content"] == "b\n"


def test_move_page_tool_honours_an_optional_base_version(wiki: Path):
    """Optional, unlike update_page's: a move cannot discard anyone's work.
    It is there for when the RENAME depends on what the page currently
    says."""
    run(create_page(path="Old.md", content="v1\n", author="m"))
    run(update_page(path="Old.md", content="v2\n", base_version="1.0", author="m"))

    with pytest.raises(RuntimeError, match="PageConflictError"):
        run(move_page(path="Old.md", new_path="New.md", author="m", base_version="1.0"))

    run(move_page(path="Old.md", new_path="New.md", author="m", base_version="1.1"))
    assert run(read_page(path="New.md"))["content"] == "v2\n"


# -- round 47 ---------------------------------------------------------------


#: Every spelling of `If-Match`'s wildcard that `storage/local.py`'s
#: `_if_match_satisfied` accepts. RFC 7232 §3.1's grammar is `"*" /
#: 1#entity-tag` -- a comma LIST -- and storage honours it as written: it
#: splits on `,` and any part that strips to `*` satisfies the precondition.
#: Round 47's guard compared the WHOLE string, so every entry below the first
#: cleared it and then clobbered a stale-read edit (round 48, measured). This
#: is the parametrized list because the property is "no spelling the consumer
#: reads as a wildcard gets through", not "the literal `*` is rejected"; a new
#: spelling goes here rather than into a second test.
#:
#: The last three arrived in round 50, from `move_page`. That tool builds its
#: header as `f'"{base_version}"'` rather than passing the value through, so a
#: value carrying its own quote and comma ASSEMBLES a wildcard the raw string
#: does not contain: `'", *, "'` becomes the header `"", *, ""`, whose middle
#: part is a bare `*`. Every entry is exercised against BOTH write tools below,
#: which is the point of one list -- `move_page` took the same argument name,
#: fed the same `_if_match_satisfied`, and had no check at all until round 50.
_WILDCARD_BASE_VERSIONS = [
    "*",
    " * ",
    "*,*",
    "1.0,*",
    "*,",
    ',"9.9", *',
    '\t*,"9.9"',
    '", *, "',
    'x", *, "y',
    'a",*,"b',
]


@pytest.mark.parametrize("wildcard", _WILDCARD_BASE_VERSIONS)
def test_update_page_refuses_the_wildcard_base_version(wiki: Path, wildcard: str):
    """`base_version` goes straight to `if_match`, and RFC 7232 §3.1 makes
    `If-Match: *` match ANY current representation -- so `"*"` was a plain
    last-write-wins overwrite, reachable from the one surface AGENTS.md
    makes "no unconditional write" a hard rule for.

    `update_page`'s own docstring tells the agent "there is no way to force
    the write past this check from here, by design", so a model that reads
    that and reaches for a wildcard is doing the ordinary thing; the surface
    has to be what refuses. It stays legal on the HTTP API, where a caller
    sends the header deliberately.

    Parametrized over `_WILDCARD_BASE_VERSIONS` since round 48: the guard has
    to parse its argument the way the code it guards does. `If-Match` is a
    comma list, so `"1.0,*"` is a wildcard to storage while a whole-string
    comparison sees an ordinary version -- the page below is at 1.1, and the
    write lands on top of it with no conflict reported.
    """
    run(create_page(path="Alpha.md", content="alice's work\n", author="alice"))
    run(update_page(path="Alpha.md", content="alice's second edit\n", base_version="1.0", author="alice"))

    with pytest.raises(RuntimeError, match=r"base_version"):
        run(update_page(path="Alpha.md", content="clobbered\n", base_version=wildcard, author="bob"))

    assert run(read_page(path="Alpha.md"))["content"] == "alice's second edit\n"

    # ...and a real version still works, so this did not just break updates.
    base = run(read_page(path="Alpha.md"))["version"]
    run(update_page(path="Alpha.md", content="bob's edit\n", base_version=base, author="bob"))
    assert run(read_page(path="Alpha.md"))["content"] == "bob's edit\n"


@pytest.mark.parametrize("wildcard", _WILDCARD_BASE_VERSIONS)
def test_move_page_refuses_the_wildcard_base_version(wiki: Path, wildcard: str):
    """Regression test for a confirmed round-50 audit finding: `move_page`
    sent `if_match=f'"{base_version}"'` -- the model's string interpolated
    into an RFC 7232 entity-tag list with no validation -- while
    `update_page`, which takes the same argument name and feeds the same
    `_if_match_satisfied`, had refused every wildcard spelling since round
    48. So `base_version='", *, "'` became the header `"", *, ""`, whose
    middle part is a bare wildcard, and the move applied against WHATEVER
    the page said now. Measured before the fix: `'x", *, "y'`, `'", *, "'`
    and `'a",*,"b'` each moved a page that had been rewritten to 1.1 since
    the agent's 1.0 read, and reported `version: 1.1` as success.

    The quoting is what both hid the hole -- a bare `*` becomes the
    ordinary tag `"*"`, so a casual probe is refused by accident rather
    than by any check -- and opened it, since nothing else could get a
    comma-separated wildcard into that header. Hence the shared
    `_WILDCARD_BASE_VERSIONS` list and one guard (`_checked_if_match`)
    that inspects the raw value AND the header built from it, rather than
    a second point check that could drift from the first the way this one
    did.

    `move_page`'s docstring makes the precondition a promise: pass it "when
    the RENAME ITSELF depends on what the page currently says ... and want
    the move to fail rather than apply if someone rewrote it in the
    meantime."
    """
    run(create_page(path="Alpha.md", content="alice's work\n", author="alice"))
    run(update_page(path="Alpha.md", content="alice's second edit\n", base_version="1.0", author="alice"))

    with pytest.raises(RuntimeError, match=r"base_version"):
        run(move_page(path="Alpha.md", new_path="Renamed.md", author="bob", base_version=wildcard))

    assert run(read_page(path="Alpha.md"))["content"] == "alice's second edit\n"

    # ...and a real version still moves, so this did not just break moves.
    base = run(read_page(path="Alpha.md"))["version"]
    run(move_page(path="Alpha.md", new_path="Renamed.md", author="bob", base_version=base))
    assert run(read_page(path="Renamed.md"))["content"] == "alice's second edit\n"


def test_a_conflict_that_is_really_a_wrong_tool_choice_says_which_tool(wiki: Path):
    """Regression test for a confirmed round-50 audit finding.

    `_as_tool_error`'s docstring argues for keeping storage's own message
    on the ground that those messages are written for a human -- and
    quoted "this page was modified by someone else" as the example. That
    string exists nowhere in the codebase. What an agent really got for
    the two commonest mistakes on a create/update-split write API was a
    bare Python `None` repr and no remedy:

        create_page on a page that exists   -> "expected None, found '1.0'"
        update_page on a page that does not -> "expected '1.0', found None"

    which is the terse-status-code shape the same docstring holds up as
    the thing it avoids ("the reason has to be in the message text itself
    or the model is left guessing what to do differently on the retry").
    A model reading the first as an ordinary version conflict retries
    `create_page` with `base_version`-shaped guesses, an argument
    `create_page` does not accept.

    Pins the remedy, and pins that an ORDINARY stale read did NOT get one
    -- the sentence is keyed off the version pair, not bolted onto every
    conflict.
    """
    run(create_page(path="E.md", content="a\n", author="m"))

    with pytest.raises(RuntimeError) as created_twice:
        run(create_page(path="E.md", content="x\n", author="m"))
    assert "update_page" in str(created_twice.value)

    with pytest.raises(RuntimeError) as updated_missing:
        run(update_page(path="Nope.md", content="x\n", base_version="1.0", author="m"))
    assert "create_page" in str(updated_missing.value)

    # An ordinary stale read is left alone: both versions are real, the
    # existing message already describes it, and the remedy is the one
    # `update_page`'s own docstring gives.
    with pytest.raises(RuntimeError) as stale:
        run(update_page(path="E.md", content="x\n", base_version="9.9", author="m"))
    assert "create_page" not in str(stale.value)
    assert "update_page" not in str(stale.value)


def test_the_move_marker_is_described_as_what_this_surface_can_actually_see(wiki: Path):
    """Regression test for a confirmed round-50 audit finding: `move_page`'s
    docstring told every agent the move "leaves a `[moved to ...]` marker
    at the old path so an old link still leads somewhere". The marker is a
    history-only commit with empty content, and there is no history tool on
    this surface at all -- so an agent could not reach it by any route, and
    a reader following an old link got "This page doesn't exist yet. Create
    this page", not a forwarding address. `docs/SPEC.md` §4.7 and
    `routers/pages.py` are careful and scope it to `GET .../history`; this
    docstring dropped the qualification, to the one audience with no
    `/history`.

    Drives every tool here after a move and pins both halves: the marker
    really is written (so the corrected sentence stays true), and nothing
    on this surface shows it.
    """
    run(create_page(path="P.md", content="body\n", author="m"))
    run(create_page(path="Linker.md", content="go [[P.md]]\n", author="m"))
    run(move_page(path="P.md", new_path="Q.md", author="m"))

    # The marker exists -- in history, which is not on this surface.
    assert [entry.message for entry in mcp_storage().get_history("P.md")] == ["[moved to Q.md]"]

    with pytest.raises(RuntimeError, match=r"Page not found: 'P.md'") as missing:
        run(read_page(path="P.md"))
    assert "Q.md" not in str(missing.value), "the old path does not forward"

    assert run(check_links(content="see [[P.md]]"))["unresolved"] == ["P.md"]
    assert run(list_pages())["paths"] == ["Linker.md", "Q.md"]
    assert [c["path"] for c in run(get_recent_changes())["changes"]] == ["Linker.md", "Q.md"]

    doc = move_page.__doc__ or ""
    assert "still leads somewhere" not in doc
    assert "rewrite_links" in doc


def test_the_embed_rule_the_instructions_deploy_is_the_one_the_renderer_implements():
    """Regression test for a confirmed round-50 audit finding: INSTRUCTIONS
    told every agent that `![[Page.md]]` "embeds and actually pulls the
    content in ... so it is not a cheap cross-reference", unconditionally.
    Only the BLOCK rule transcludes -- `render.py`'s inline embed renderer
    says so in its own comment, because it is registered on the inline
    parser and can only emit inline-safe markup. In a list item, a table
    cell, a blockquote, a heading, a callout body, inside emphasis or
    mid-sentence, the same syntax renders `↳ embeds <a>Page.md</a>`: a
    link. INSTRUCTIONS' own callout and table sections teach agents to
    write inside exactly those constructs, and its warning ("use a plain
    `[[link]]` unless you mean for the text to appear inline") is the kind
    that makes a model AVOID the syntax rather than predict it.

    Pinned against the real renderer rather than by reading the prose, so
    the deployed instruction cannot drift from the behaviour it describes.
    """
    from wiki_api.mcp_server import INSTRUCTIONS  # noqa: PLC0415
    from wiki_api.render import embed_context, render_page_html  # noqa: PLC0415

    def html(markdown: str) -> str:
        return render_page_html(
            markdown,
            ["Real.md"],
            embed=embed_context(lambda path: "# Real\n\nTHE BODY OF REAL\n"),
        )

    assert "THE BODY OF REAL" in html("![[Real.md]]\n"), "the block form still transcludes"

    inline_positions = {
        "list item": "- ![[Real.md]]\n",
        "table cell": "| a |\n|---|\n| ![[Real.md]] |\n",
        "blockquote": "> ![[Real.md]]\n",
        "heading": "# ![[Real.md]]\n",
        "mid-sentence": "before ![[Real.md]] after\n",
        "emphasis": "**![[Real.md]]**\n",
    }
    for label, markdown in inline_positions.items():
        rendered = html(markdown)
        assert "THE BODY OF REAL" not in rendered, f"{label} does not transclude"
        assert "wiki-embed-note" in rendered, f"{label} renders the labeled link"

    # ...and the deployed rule says so, rather than promising transclusion
    # everywhere.
    assert "ON A LINE OF ITS OWN" in INSTRUCTIONS
    assert "ONLY that block\n  position transcludes" in INSTRUCTIONS


# -- round 48 ---------------------------------------------------------------


def test_the_table_pipe_rule_the_instructions_deploy_is_the_one_the_renderer_implements():
    """INSTRUCTIONS is the DEPLOYED copy of this wiki's markup rules, so a
    rule that is wrong there is wrong in every agent's context window.

    For three rounds this paragraph documented a renderer defect and told
    agents to route around it. Round 47 said to escape ANY content pipe in a
    table cell, "a wikilink's display pipe included", with
    `[[Page.md#H\\|shown]]` as the example -- which worked for a reason that
    did not generalise (the backslash landed in the HEADING, and
    `slugify_heading()` dropped it). Round 48 replaced that with "There is
    ONE pipe the backslash does not fix". Round 52 measured two more shapes
    with the same cause and different consequences and enumerated all four,
    ending on "in a table cell, write the wikilink WITHOUT an alias unless
    the pipe you are escaping sits after a `#heading`".

    **All of that was symptom management, and it is gone.** The defect was
    the renderer's: the wikilink rule was the one inline construct in this
    pipeline that ignored a backslash escape mistune honours everywhere
    else, because a wikilink match claims its whole span RAW before the
    `escape` rule can act. `markup.link_parts()` removes it, so every one of
    the four shapes now works, and this test pins the instruction to that.

    **What round 54 added is the other direction.** Having stopped
    under-claiming, the paragraph then over-claimed: it opened "escape ANY
    pipe you mean as content", and the ALIAS TEXT is a position where that
    is false -- `link_parts()` reads the target and the heading, and nothing
    reads `display`, so the backslash stays on screen. An over-broad rule in
    INSTRUCTIONS is a false instruction at scale, so the exception is named
    there and measured here.

    Pinned against the real renderer rather than by reading the prose, so
    the instruction cannot drift from the behaviour it describes -- and the
    prose assertions at the end are NEGATIVE plus two positives, so a
    revival of any of the three retired work-arounds, or of the unqualified
    opening sentence, fails here.
    """
    from wiki_api.markup import extract_asset_embed_targets, extract_wikilinks  # noqa: PLC0415
    from wiki_api.mcp_server import INSTRUCTIONS  # noqa: PLC0415
    from wiki_api.render import render_page_html  # noqa: PLC0415

    def cell(link: str, **kw) -> str:
        return render_page_html(f"| a | b |\n|---|---|\n| {link} | y |\n", ["Page.md"], **kw)

    # Every spelling INSTRUCTIONS now names as working, each in a cell.
    for link, href in (
        (r"[[Page.md]]", "/wiki/Page.md"),
        (r"[[Page.md\|shown]]", "/wiki/Page.md"),
        (r"[[Page.md#Heading\|shown]]", "/wiki/Page.md#heading"),
        (r"[[Page.md#^blk\|shown]]", "/wiki/Page.md#blk"),
    ):
        html = cell(link)
        assert "<table" in html, link
        assert f'<a class="wikilink" href="{href}"' in html, html
        assert "wikilink-new" not in html, link

    # ...including the attachment embed, which used to leave the attachment
    # world entirely and be reported under `unresolved` instead of
    # `unresolved_assets`.
    embed = cell(r"![[logo.png\|label]]", asset_paths=["attachments/logo.png"])
    assert "<table" in embed
    assert 'src="/assets/attachments/logo.png"' in embed
    assert extract_asset_embed_targets(r"| ![[logo.png\|label]] |") == {"logo.png"}

    # The extractor names the same page the href does, which is the half
    # `/graph`, `check_links` and the backlink list read.
    assert [link.target for link in extract_wikilinks(r"| [[Page.md\|shown]] |")] == ["Page.md"]

    # The two spellings INSTRUCTIONS still warns about, and why: both put a
    # LIVE pipe in the row, so the whole table falls back to a paragraph.
    for still_broken in (r"[[Page.md\\|shown]]", "[[Page.md\\ |shown]]", r"[[Page.md|shown]]"):
        assert "<table" not in cell(still_broken), still_broken

    # The ALIAS TEXT is the one position the escape is not removed, and the
    # paragraph opened with an unqualified "escape ANY pipe you mean as
    # content" for one round -- an over-broad rule in a string that is in
    # every agent's context window. Escaped, the table lives and the target
    # is right, but the backslash is on screen; live, the alias is right and
    # the table is gone. Both halves are measured here because the
    # instruction now names both.
    escaped_alias = cell(r"[[Page.md\|a\|b]]")
    assert "<table" in escaped_alias
    assert '<a class="wikilink" href="/wiki/Page.md">a\\|b</a>' in escaped_alias, escaped_alias
    assert "<table" not in cell(r"[[Page.md\|a|b]]")
    assert ">a|b</a>" in cell(r"[[Page.md\|a|b]]")
    # ...including an embed's label, which lands in the alt text.
    labelled = cell(r"![[logo.png\|a\|b]]", asset_paths=["attachments/logo.png"])
    assert "<table" in labelled
    assert 'alt="a\\|b"' in labelled, labelled
    # ...and it is not a table wart: the same backslash shows in a paragraph.
    assert ">a\\|b</a>" in render_page_html(r"see [[Page.md\|a\|b]] here", ["Page.md"])
    # The remedy the instruction gives, which is the only one that works.
    outside = cell(r"[[Page.md\|a]] \| b")
    assert "<table" in outside
    assert ">a</a> | b" in outside, outside

    # The three retired work-arounds must not come back, and the properties
    # the paragraph now states have to be in it.
    assert "Drop the alias" not in INSTRUCTIONS
    assert "display pipe included" not in INSTRUCTIONS
    assert "There is ONE pipe" not in INSTRUCTIONS
    assert "WITHOUT an\n  alias" not in INSTRUCTIONS
    assert "escape ANY pipe" not in INSTRUCTIONS
    assert "You do\n  not have to drop the alias" in INSTRUCTIONS
    assert "escaped BACKSLASH followed by a LIVE pipe" in INSTRUCTIONS
    assert "The one place the escape is NOT removed is inside the ALIAS TEXT" in INSTRUCTIONS


# -- round 51 ---------------------------------------------------------------


#: The character classes `dependencies.get_author()` refuses in
#: `X-Wiki-Author` and that reached `rcs.commit(author=...)` unchecked
#: through every MCP write tool until round 51. One list, driven against all
#: three write tools below, because the property is "this surface applies the
#: author rules the HTTP one does", not "ESC is rejected".
#:
#: U+202E is the one with a named consequence: `config._BIDI_CONTROL_CODEPOINTS`
#: documents it as CVE-2021-42574 "Trojan Source" text spoofing that
#: `html.escape()` does not neutralise, and it reached the rendered
#: `/wiki/{path}` and `/recent-changes` HTML verbatim.
_REFUSED_AUTHORS = [
    "alice‮dm.exe",  # bidi override -- spoofs the displayed name
    "a\x1b[31mred",  # ESC -- ANSI escape, durable in .srcs history
    "a\x00b",  # NUL
    "a\nnot-a-name",  # an author name is a single line
    "a\x85b",  # Unicode NEL
]


@pytest.mark.parametrize("author", _REFUSED_AUTHORS)
def test_create_page_refuses_an_author_the_http_surface_refuses(wiki: Path, author: str):
    """Regression test for a confirmed round-51 audit finding: every rule
    this app states about an author name lived on the HTTP path only.

    `dependencies.get_author()` caps `X-Wiki-Author` at 200 characters and
    rejects everything `config._has_control_character()` flags; storage
    deliberately validates only `path`; so nothing between the model and
    `rcs.commit(author=...)` checked anything at all. The guarded surface
    was the one with no authentication, and the token-gated one was the
    unguarded one -- confirmed by writing all five values below through
    `create_page` and reading them back out of `get_recent_changes`.
    """
    with pytest.raises(RuntimeError, match=r"author must not contain control characters"):
        run(create_page(path="Spoof.md", content="body\n", author=author))
    # ...and nothing was written: the check runs before the storage call.
    assert run(list_pages())["paths"] == []


@pytest.mark.parametrize("author", _REFUSED_AUTHORS)
def test_update_page_refuses_an_author_the_http_surface_refuses(wiki: Path, author: str):
    run(create_page(path="Spoof.md", content="v1\n", author="alice"))
    with pytest.raises(RuntimeError, match=r"author must not contain control characters"):
        run(update_page(path="Spoof.md", content="v2\n", base_version="1.0", author=author))
    assert run(read_page(path="Spoof.md"))["content"] == "v1\n"


@pytest.mark.parametrize("author", _REFUSED_AUTHORS)
def test_move_page_refuses_an_author_the_http_surface_refuses(wiki: Path, author: str):
    run(create_page(path="Old.md", content="v1\n", author="alice"))
    with pytest.raises(RuntimeError, match=r"author must not contain control characters"):
        run(move_page(path="Old.md", new_path="New.md", author=author))
    assert run(list_pages())["paths"] == ["Old.md"]


def test_the_author_cap_is_the_same_two_hundred_characters_on_both_write_surfaces(wiki: Path, client):
    """Pins the cap as an ABSOLUTE number on both surfaces, and drives each
    one at the boundary rather than reading its constant back.

    200 characters, exactly. `dependencies.get_author()` spells it as a
    literal in its own body and `mcp_server._MAX_AUTHOR_CHARS` restates it,
    so there is nothing to import and no shared symbol to make them agree
    -- this test is what does. Before round 51 the MCP side had no cap at
    all: a 100,000-character author committed permanently into `.srcs`
    history, which has no amend operation.
    """
    assert len("a" * 200) == 200

    # MCP: 200 accepted, 201 refused.
    run(create_page(path="At.md", content="x\n", author="a" * 200))
    with pytest.raises(RuntimeError, match=r"author must be at most 200 characters \(got 201\)"):
        run(create_page(path="Over.md", content="x\n", author="a" * 201))
    assert run(list_pages())["paths"] == ["At.md"]

    # HTTP: the same two values, the same verdicts.
    assert (
        client.put("/pages/http-at.md", json={"content": "x"}, headers={"X-Wiki-Author": "a" * 200}).status_code == 201
    )
    over = client.put("/pages/http-over.md", json={"content": "x"}, headers={"X-Wiki-Author": "a" * 201})
    assert over.status_code == 422
    assert over.json()["detail"] == "X-Wiki-Author header must be at most 200 characters"


@pytest.mark.parametrize("value", ["before\x1b[2Jafter", "safe‮txt.exe", "a\x00b"])
def test_create_page_refuses_content_and_message_control_characters(wiki: Path, value: str):
    """The narrow check `schemas.PageWriteRequest` applies to the same two
    fields over HTTP -- `\\n`/`\\r`/`\\t` stay legal, everything else in the
    control range does not. Both fields went through this surface unchecked
    until round 51."""
    with pytest.raises(RuntimeError, match=r"content must not contain control characters"):
        run(create_page(path="C.md", content=value, author="alice"))
    with pytest.raises(RuntimeError, match=r"message must not contain control characters"):
        run(create_page(path="M.md", content="body\n", author="alice", message=value))
    assert run(list_pages())["paths"] == []


def test_ordinary_multiline_content_and_messages_still_write(wiki: Path):
    """The other half of the check above: the narrow predicate, not the wide
    one. A markdown body with CRLF and a tab, and a two-line commit message,
    are ordinary content and must still write.

    The CRLF comes back as `\\n` -- storage normalizes line endings on the
    way in, which is a separate, long-standing behaviour and not this
    check refusing anything."""
    run(
        create_page(
            path="Fine.md",
            content="# Title\r\n\n- one\n\tindented\n",
            author="alice",
            message="line one\nline two\n",
        )
    )
    assert run(read_page(path="Fine.md"))["content"] == "# Title\n\n- one\n\tindented\n"
    assert run(get_recent_changes(limit=1))["changes"][0]["message"] == "line one\nline two\n"


def test_the_message_cap_is_the_same_two_thousand_utf8_bytes_on_both_write_surfaces(wiki: Path, client):
    """Pins the message cap as an ABSOLUTE number -- 2,000 UTF-8 BYTES, not
    code points -- and drives both surfaces at the boundary.

    Bytes rather than characters is the round-31 fix `schemas._MAX_MESSAGE_BYTES`
    documents, so the Korean case is the one that shows the unit: 667 Korean
    characters are 2,001 bytes and must be refused even though 667 is far
    under 2,000. Before round 51 the MCP side had no cap at all.
    """
    assert len(("m" * 2000).encode("utf-8")) == 2000
    assert len(("가" * 667).encode("utf-8")) == 2001

    run(create_page(path="At.md", content="x\n", author="alice", message="m" * 2000))
    with pytest.raises(RuntimeError, match=r"message is too large \(2001 UTF-8 bytes\) -- the cap is 2000 bytes"):
        run(create_page(path="Over.md", content="x\n", author="alice", message="m" * 2001))
    with pytest.raises(RuntimeError, match=r"message is too large \(2001 UTF-8 bytes\) -- the cap is 2000 bytes"):
        run(create_page(path="OverKo.md", content="x\n", author="alice", message="가" * 667))
    assert run(list_pages())["paths"] == ["At.md"]

    assert client.put("/pages/http-at.md", json={"content": "x", "message": "m" * 2000}).status_code == 201
    over = client.put("/pages/http-over.md", json={"content": "x", "message": "가" * 667})
    assert over.status_code == 422
    assert "the cap is 2000 bytes" in over.text


def test_list_pages_prefix_is_a_string_prefix_and_the_docstring_says_so(wiki: Path):
    """Regression test for a confirmed round-51 audit finding: the docstring
    an agent reads as this tool's schema description said "under `prefix`"
    -- which names a folder -- while the body is a bare `str.startswith`.

    Round 47 read that as imprecise-but-not-false because `prefix='notes/'`
    does give folder semantics; round 51's point is that nothing told the
    caller the slash was what made the difference, and this docstring is
    the only statement of these semantics anywhere in the app. Both halves
    are asserted here: the behaviour, and that the text describes it.
    """
    for path in ("notes/a.md", "notes/b.md", "notes-archive/old.md", "notebook.md", "other/c.md"):
        run(create_page(path=path, content="x\n", author="alice"))

    # A sibling folder and a sibling FILE both match the slash-less prefix.
    assert run(list_pages(prefix="notes"))["paths"] == ["notes-archive/old.md", "notes/a.md", "notes/b.md"]
    assert run(list_pages(prefix="note"))["count"] == 4
    # ...and the trailing slash is what means the folder.
    assert run(list_pages(prefix="notes/"))["paths"] == ["notes/a.md", "notes/b.md"]

    doc = list_pages.__doc__ or ""
    assert "under `prefix`" not in doc, "the docstring promises folder containment the code does not implement"
    assert "STARTS WITH" in doc
    assert 'prefix="notes/"' in doc, "the docstring has to say the trailing slash is what means a folder"


@pytest.mark.parametrize("token", ["비밀번호", "café-token", "Müller2024", "naïve"])
def test_a_non_ascii_token_authenticates_with_the_bytes_clients_actually_send(token: str):
    """Regression test for a confirmed round-51 audit finding: the gate
    decoded the wire value `latin-1` and compared it against the configured
    token re-encoded as UTF-8.

    For a token whose codepoints are all above U+00FF -- a Korean
    passphrase, the ordinary case for this deployment -- that comparison
    was UNSATISFIABLE: `latin-1` decoding cannot produce U+BE44, so no
    bytes any client could send would ever match. `WIKI_MCP_TOKEN=비밀번호`
    mounted the endpoint, passed startup validation, served `/health` 200
    and then 401'd the correct token forever.

    The header is built from raw bytes rather than handed to the client as
    a `str` deliberately: httpx2 -- what the official `mcp` client uses --
    raises `UnicodeEncodeError` rather than send a non-ASCII header value,
    so a `str` here would test the client library, not this gate.
    """
    gate = TestClient(BearerTokenMiddleware(_ok_app, token))
    wire = b"Bearer " + token.encode("utf-8")
    resp = gate.post("/", json={}, headers={b"Authorization": wire})
    assert resp.status_code == 200, "the configured token cannot authenticate"
    assert resp.text == "reached"

    assert gate.post("/", json={}, headers={b"Authorization": b"Bearer wrong"}).status_code == 401


def test_an_ascii_token_is_unaffected_by_the_encoding_fix(gated: TestClient):
    """`openssl rand -hex 32`, which the README recommends, is byte-identical
    under either encoding -- the fix above must not have moved it."""
    assert gated.post("/", json={}, headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200
    assert gated.post("/", json={}, headers={"Authorization": "Bearer nope"}).status_code == 401


def test_the_gate_reads_the_first_authorization_header_like_the_rest_of_the_app(gated: TestClient):
    """Regression test for a confirmed round-51 audit finding:
    `dict(scope["headers"])` collapses a repeated field to its LAST
    occurrence, so the one gate in front of the write surface resolved
    `Authorization` differently from Starlette's `Headers.get` -- what the
    mounted SDK app and every FastAPI route in this process use -- which
    returns the FIRST.

    Measured before the fix: valid-then-invalid was a 401 and the same two
    lines reversed a 200. Both orders now answer on the first line, so an
    appended second one cannot flip the verdict by where it lands.
    """
    good, bad = f"Bearer {TOKEN}", "Bearer nope"

    def two(first: str, second: str) -> int:
        # Raw ASGI, because httpx collapses repeated headers before sending.
        recorded: list[int] = []

        async def call() -> None:
            scope = {
                "type": "http",
                "method": "POST",
                "path": "/",
                "headers": [(b"authorization", first.encode()), (b"authorization", second.encode())],
            }

            async def receive() -> dict:
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message: dict) -> None:
                if message["type"] == "http.response.start":
                    recorded.append(message["status"])

            await BearerTokenMiddleware(_ok_app, TOKEN)(scope, receive, send)

        run(call())
        return recorded[0]

    assert two(good, bad) == 200, "a second, appended header must not revoke the first"
    assert two(bad, good) == 401, "the gate must not accept a credential the app behind it would not read"
    assert two("", good) == 401


# -- round 52 ---------------------------------------------------------------


def test_which_wire_encoding_of_a_latin1_range_token_authenticates_is_pinned():
    """Regression test for a confirmed round-52 audit finding, and the band
    round 51's fix moved without saying so.

    `BearerTokenMiddleware`'s docstring justified encoding the expected token
    as UTF-8 with two claims, and both are false. Re-measured for round 52:

      "UTF-8 is what every mainstream client puts on the wire for a non-ASCII
      header" -- CPython's own `http.client.HTTPConnection.putheader` encodes
      a `str` header value as LATIN-1, and `requests`/`urllib3` sit on it.
      `curl` sends raw UTF-8. Both are mainstream and they disagree.

      "the official `mcp` client's httpx2 refuses to build a latin-1 one at
      all" -- httpx refuses to build ANY non-ASCII header value, raising
      `UnicodeEncodeError` client-side before a request exists. A non-ASCII
      token does not work with the official client under either encoding.

    Above U+00FF the old comparison was unsatisfiable, so nothing could
    regress. Between U+0080 and U+00FF -- `café`, `Müller2024` -- the old
    code matched a latin-1 sender and the new code matches a UTF-8 one
    instead. Re-measured A/B against a local re-implementation of the parent
    behaviour: `café` over the latin-1 wire went 200 -> 401, over the UTF-8
    wire 401 -> 200, and an ASCII token was 200 either way.

    Not a security weakening -- both spellings derive from the same secret
    and only one is ever accepted -- but a swap of which client can
    authenticate, and the reason the README's ASCII recommendation is the one
    to follow. Pinned as behaviour so the corrected docstring cannot drift
    back into a claim nobody drives."""
    import http.client
    import inspect

    import anyio
    import httpx

    token = "café"

    def status_for(wire: bytes) -> int:
        # Driven as raw ASGI, not through `TestClient`: httpx normalises a
        # bytes header value by decoding it latin-1 and re-encoding it UTF-8
        # (verified -- `b"Bearer caf\xe9"` arrives in the scope as
        # `b"Bearer caf\xc3\xa9"`), so a TestClient cannot put latin-1 bytes
        # on this wire at all, and a test written through it would silently
        # assert the same encoding twice.
        sent: list[dict] = []

        async def send(message: dict) -> None:
            sent.append(message)

        async def drive() -> None:
            scope = {"type": "http", "headers": [(b"authorization", wire)]}

            async def receive() -> dict:  # pragma: no cover -- the gate never reads the body
                return {"type": "http.request", "body": b""}

            await BearerTokenMiddleware(_ok_app, token)(scope, receive, send)

        anyio.run(drive)
        return next(m["status"] for m in sent if m["type"] == "http.response.start")

    assert status_for(b"Bearer " + token.encode("utf-8")) == 200, "a curl-shaped client authenticates"
    assert status_for(b"Bearer " + token.encode("latin-1")) == 401, (
        "a requests/urllib3-shaped client does not, and that is the band round 51 moved"
    )

    # The two wire facts the corrected docstring rests on.
    assert "encode('latin-1')" in inspect.getsource(http.client.HTTPConnection.putheader)
    with pytest.raises(UnicodeEncodeError):
        httpx.Headers({"authorization": f"Bearer {token}"})

    doc = BearerTokenMiddleware.__doc__ or ""
    # The two refuted sentences survive only as quotations being corrected --
    # deleting them would leave a later reader free to re-derive them -- so
    # what is pinned is that each is followed by its correction.
    assert "measured both of them false" in doc
    assert "encodes a `str` header value as LATIN-1" in doc
    assert "refuses to build ANY non-ASCII header value" in doc
    assert "U+0080-U+00FF" in doc, "the band this change moved has to be written down"
