"""Runtime configuration for the wiki API, overridable via `WIKI_*` env vars."""

import contextvars
import difflib
import logging
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from dotenv import dotenv_values
from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

#: The level names `WIKI_LOG_LEVEL` accepts, enumerated rather than taken from
#: `logging` itself. `logging.getLevelNamesMapping()` would also answer for
#: any level a library happened to register (`TRACE`, `NOTICE`), which is a
#: moving target set by whatever is installed; and the module's own
#: `getLevelName()` cannot be used as a check at all -- see
#: `Settings._reject_unknown_log_level`. `NOTSET` is deliberately absent: as
#: `basicConfig(level=...)` it means "log everything", which is DEBUG under a
#: name that reads like "off".
_LOG_LEVELS = frozenset({"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"})


def _dotenv_keys(env_file: object) -> list[str]:
    """The variable names declared in `env_file`, or `[]` if unreadable.

    Best-effort on purpose: this feeds a typo WARNING, so a missing,
    unreadable or malformed `.env` must never be able to fail startup --
    the real configuration load has already succeeded by the time this is
    called, and an app that boots correctly must not then die trying to
    tell you about a possible typo.

    `python-dotenv` is not a new dependency: `pydantic-settings` is what
    parses `env_file` in the first place and already requires it.
    """
    if not isinstance(env_file, str) or not env_file:
        return []
    try:
        return [key for key in dotenv_values(env_file) if key]
    except OSError:
        return []


#: The 9 Unicode "explicit bidirectional formatting" and "isolate" control
#: characters -- LRE/RLE/PDF/LRO/RLO (U+202A-U+202E) and LRI/RLI/FSI/PDI
#: (U+2066-U+2069). Found auditing this in round 42: none of these is an
#: ASCII control character or DEL, so `_is_unsafe_control_or_bidi_codepoint()`
#: below (and every check built on it, previously each independently only
#: checking `ord(ch) < 0x20 or ord(ch) == 0x7F`) let every one of them
#: straight through unfiltered -- into page paths (`storage/local.py`'s
#: `_normalize_rel_path()`), `X-Wiki-Author`, and page `content`/`message`
#: alike. RLO (U+202E) specifically is the well-known "Trojan Source"
#: filename/text-spoofing primitive (the same technique CVE-2021-42574
#: named): it reverses the VISUAL rendering order of every character after
#: it until a PDF/end-of-line, with no change to the actual byte sequence
#: -- so a page path like `notes/evil‮gnp.exe.md` (bytes: "evil",
#: RLO, "gnp.exe", ".md") *displays* as `notes/evilexe.png.md` in any
#: bidi-aware terminal/file manager/browser, while the real, durably
#: persisted filename (and the literal string `html.escape()`'d -- never
#: bidi-neutralized -- into every sidebar/breadcrumb/title/doc-header this
#: app's own `moziwiki/routers/views.py`/`templates/` render) is the
#: reversed-looking one. An unauthenticated client (no auth exists in this
#: POC, GPC-188) can inflict this on every anonymous visitor to that page,
#: permanently: `.srcs` history is never deleted even by `delete_page()`,
#: and the page cannot be renamed out of trouble either. This used to say
#: "there's no path-rename operation", which rotted when `move_page()`
#: shipped -- found auditing this in round 47. There IS one (storage,
#: `POST /pages/{path}/move`, and the MCP `move_page` tool); it just
#: cannot help here, because `_normalize_rel_path()` applies this same
#: policy to a move's SOURCE path, so the rename is refused at the gate
#: that should have refused the create. LRM/RLM (U+200E/U+200F,
#: deliberately NOT included here) are plain directional MARKS, not
#: override/embedding/isolate controls -- they don't reorder surrounding
#: text the way these 9 do, and are ordinary, legitimate punctuation in
#: real RTL-language (Hebrew/Arabic) prose; blocking them would be
#: over-broad for no matching security benefit.
_BIDI_CONTROL_CODEPOINTS = frozenset({0x202A, 0x202B, 0x202C, 0x202D, 0x202E, 0x2066, 0x2067, 0x2068, 0x2069})

#: NEL (U+0085, a C1 control character -- `ord() == 0x85`, which is
#: neither `< 0x20` nor `== 0x7F`, so the pre-round-42 ASCII-only check
#: missed it entirely), LINE SEPARATOR (U+2028), and PARAGRAPH SEPARATOR
#: (U+2029) -- found auditing this in round 42, alongside
#: `_BIDI_CONTROL_CODEPOINTS` above. Python's own `str.splitlines()`
#: treats all three as line breaks (verified directly:
#: `"alice pwned".splitlines() == ["alice", "pwned"]`), the same way
#: it treats a literal `\n` -- so any external, line-oriented tooling that
#: assumes "one filename per line" (an `ls`-style directory dump, a naive
#: backup/sync script) can be fooled by one of these embedded in a page
#: path exactly as if it contained a real newline, even though it isn't
#: the ASCII `\n` byte this app's earlier control-character checks (round
#: 32/41) were built to catch.
_UNICODE_LINE_BREAK_CODEPOINTS = frozenset({0x85, 0x2028, 0x2029})

#: The C1 control range, U+0080-U+009F, in full -- found auditing this in
#: round 52. Until then exactly ONE of its 32 members was refused, NEL
#: (U+0085), and only on the `str.splitlines()` grounds the set above
#: argues; the comment there already names this range as the class "the
#: pre-round-42 ASCII-only check missed entirely" and then covered one
#: codepoint of it.
#:
#: The other 31 include the 8-bit spellings of precisely the control
#: functions the round-41 guard was written against: U+009B is CSI, the
#: 8-bit equivalent of `ESC [`; U+009D is OSC (`ESC ]`); U+008F is SS3. So
#: `dependencies.get_author()`'s stated threat -- "ESC (0x1B), the trigger
#: for ANSI/terminal escape sequences" -- was blocked in its 7-bit
#: spelling and admitted in its 8-bit one, by this same predicate, for
#: page paths, author names and `root`/`history_dirname` alike. Measured:
#: `PUT /pages/%1B31mred.md` -> 400 "path must not contain control
#: characters", `PUT /pages/%C2%9B31mred.md` -> 201 Created, with a file
#: literally named `\x9b31mred.md` in the vault and its name committed to
#: `.srcs`, where history is never deleted. That is the asymmetry this set
#: removes; no claim is made here about any particular terminal's C1
#: handling, and unlike NEL these do not fool `str.splitlines()`.
#:
#: Not over-broad, which is the thing worth checking before widening a
#: refusal: U+0080-U+009F carry no assigned characters in Unicode at all,
#: so nothing legitimate spells anything with them. The nearby printable
#: Latin-1 letters a European name really uses (`ü` = U+00FC, `é` =
#: U+00E9) live at U+00A0 and above and are untouched, and
#: `dependencies._fix_latin1_mojibake` runs BEFORE this check, so a UTF-8
#: name arriving as mojibake is repaired into real text first rather than
#: being refused for the C1 bytes the mojibake would otherwise contain.
#: Measured against the vault this repo actually serves: 113 pages, zero
#: filenames and zero bytes of page content anywhere in U+0080-U+009F.
_C1_CONTROL_CODEPOINTS = frozenset(range(0x80, 0xA0))


def _is_unsafe_control_or_bidi_codepoint(ch: str) -> bool:
    """True if the single character `ch` is unsafe for a short, single-line
    identifier this app treats as plain text everywhere (a page path, an
    author name, `root`/`history_dirname`) to contain -- the ASCII C0
    control range (0x00-0x1F) and DEL (0x7F) `_has_control_character()`
    already checked before round 42, UNIONED with the Unicode line-break
    and bidi-control codepoints found auditing this in round 42 and with
    the whole C1 control range added in round 52 (see
    `_UNICODE_LINE_BREAK_CODEPOINTS`/`_BIDI_CONTROL_CODEPOINTS`/
    `_C1_CONTROL_CODEPOINTS`'s own docstrings for the full reasoning on
    each). `_UNICODE_LINE_BREAK_CODEPOINTS` and `_C1_CONTROL_CODEPOINTS`
    overlap by one member, U+0085, and both keep it: the C1 set refuses it
    for being a control code, the line-break set for the separate fact
    that `str.splitlines()` breaks on it, and neither reason depends on
    the other holding.

    A single shared predicate -- not independently re-implemented per call
    site -- specifically BECAUSE the pre-round-42 shape of this exact
    check was already duplicated three separate times (this function, the
    identical-looking inline check `storage/local.py`'s
    `_normalize_rel_path()` had before this fix, and `schemas.py`'s
    narrower `_has_dangerous_control_character()`), and the widening this
    round needed to make wasn't applied to any of the three until an
    auditor went looking specifically -- exactly the drift risk an
    independently-duplicated "same check" always carries. `storage/
    local.py` now imports and calls `_has_control_character()` (below)
    directly instead of keeping its own copy; `schemas.py` imports THIS
    function specifically (not `_has_control_character()`) since it needs
    to carve out `\\n`/`\\t` for its own, deliberately narrower policy --
    see that module's own docstring on why.
    """
    cp = ord(ch)
    return (
        cp < 0x20
        or cp == 0x7F
        or cp in _C1_CONTROL_CODEPOINTS
        or cp in _UNICODE_LINE_BREAK_CODEPOINTS
        or cp in _BIDI_CONTROL_CODEPOINTS
    )


def _has_control_character(value: str) -> bool:
    """True if `value` contains any character
    `_is_unsafe_control_or_bidi_codepoint()` (above) flags -- the exact
    same check `LocalFileStorage._normalize_rel_path()` already applies to
    client-supplied page paths (storage/local.py), extended here (found
    auditing this in round 32) to the two config-sourced strings -- `root`
    and `history_dirname` -- that get concatenated into every single
    history-file path this app ever builds, via `_history_fs_path()`. A
    `history_dirname` (or `root`) containing an embedded control character
    -- most importantly '\\n', a realistic operator mistake via a
    multi-line YAML/K8s ConfigMap value, a stray newline surviving in a
    `.env` file, or a copy-paste artifact -- silently defeats SimpleRCS's
    own path-vs-raw-content detection heuristic (`SimpleRCS.__init__`
    treats any string containing '\\n' as literal RCS content to parse
    into memory, not a file path to open/create on disk) -- which, unlike
    the identical class of bug already fixed for page paths, doesn't fail
    loudly: it just silently never creates a `.srcs` history file at all,
    for every page, for the life of the process. The observable damage is
    severe: `GET .../history` permanently returns `[]` even after many
    successful-looking writes, If-Match/If-None-Match optimistic
    concurrency is completely broken (there's never any real persisted
    version to compare against), and the `rcs.commit()` return value --
    set verbatim into the public `ETag` response header and the JSON
    `version` field on every read/write -- ends up contaminated with the
    server's own absolute filesystem path plus raw internal RCS block
    text, a genuine information disclosure with a literal embedded
    newline inside an HTTP header value.

    As of round 42, ALSO rejects Unicode line-break codepoints
    (NEL/LINE SEPARATOR/PARAGRAPH SEPARATOR) and bidi-control codepoints
    (LRE/RLE/PDF/LRO/RLO/LRI/RLI/FSI/PDI) -- see
    `_is_unsafe_control_or_bidi_codepoint()`'s own docstring, and
    `_BIDI_CONTROL_CODEPOINTS`/`_UNICODE_LINE_BREAK_CODEPOINTS`'s, for the
    full reasoning on each. `root`/`history_dirname` have exactly the same
    "no legitimate reason to contain any of these" shape as a page path or
    author name, so the widened check applies here unchanged.
    """
    return any(_is_unsafe_control_or_bidi_codepoint(ch) for ch in value)


# Side-channel for `_no_unrecognized_wiki_env_vars` below to learn which
# field names, if any, the CALLER explicitly passed as `__init__` kwargs --
# see that validator's own docstring (round 27) for why this exists and why
# a plain instance/private attribute can't do the same job. A ContextVar
# (not a plain module global) so this is safe even if `Settings(...)` is
# ever constructed concurrently from multiple threads/tasks -- each
# construction gets its own isolated value, never leaking into another's.
_explicit_init_fields: contextvars.ContextVar[frozenset[str]] = contextvars.ContextVar(
    "_explicit_init_fields",
    default=frozenset(),
)


class Settings(BaseSettings):
    """Application settings, sourced from environment variables (prefix `WIKI_`).

    Example:
        WIKI_ROOT=/data/wiki uv run python -m uvicorn moziwiki.main:app
    """

    model_config = SettingsConfigDict(
        env_prefix="WIKI_",
        # A `.env` beside the process's working directory, for the one
        # setting nobody wants in shell history: `WIKI_MCP_TOKEN`. Real
        # environment variables still win over it (pydantic-settings'
        # documented precedence), so a systemd `EnvironmentFile=` or a
        # container's `--env-file` keeps overriding a stale local file
        # rather than being shadowed by it.
        # `WIKI_ENV_FILE` names the file; empty means DON'T read one. Not
        # a `Settings` field -- it decides where fields come from, so it has
        # to be resolved before the model exists (and a field would make it
        # self-referential).
        #
        # The opt-out is what the test suite uses. Without it, `pytest` run
        # from a checkout that has a `.env` picks up the developer's real
        # `WIKI_MCP_TOKEN`, `main.py` mounts the MCP app at import because
        # of it, and every `TestClient` after the first dies on
        # `StreamableHTTPSessionManager .run() can only be called once per
        # instance` -- a suite whose result depends on an untracked file in
        # the working directory. Found the moment a `.env` first existed
        # here; see tests/conftest.py.
        #
        # It also earns its keep in production: point it at
        # `/run/secrets/wiki.env` or a systemd credential path instead of
        # requiring the file to sit in the working directory.
        env_file=os.environ.get("WIKI_ENV_FILE", ".env") or None,
        env_file_encoding="utf-8",
        # REQUIRED, not a preference. pydantic-settings defaults to
        # `extra="forbid"`, and while that only ever filtered *environment
        # variables* by `env_prefix` (unprefixed ones were never seen at
        # all), every key in a `.env` file is parsed and offered to the
        # model. One `.env` shared with anything else -- a DATABASE_URL, a
        # colleague's API key, the shape most `.env` files actually have --
        # would then crash this app at import with `extra_forbidden` on a
        # variable that has nothing to do with it. Verified directly before
        # adding `env_file`, which is why both landed together.
        #
        # This does NOT weaken typo detection: that never came from
        # `extra` (see `_no_unrecognized_wiki_env_vars` below, which exists
        # precisely because unrecognized `WIKI_*` variables were always
        # silently ignored) and that validator now reads the `.env` file
        # too, so a typo there is flagged exactly like one in the
        # environment.
        extra="ignore",
    )

    root: Path = Path("./wiki_data")
    """Directory holding the live `.md` pages that make up the wiki tree."""

    history_dirname: str = ".srcs"
    """Hidden directory (relative to `root`) mirroring `root`'s layout, holding
    one SimpleRCS `.srcs` history file per page. Kept out of `root` itself so
    `root` stays a clean, browsable file tree — see GPC-185 (open decision)."""

    engine: Literal["auto", "srcs", "git", "rcs", "rcslite"] = "auto"
    """What keeps page history. `srcs`: SimpleRCS files. `git`: the repository
    `root` is the top of, for a GitHub Wiki checkout. `rcs` and `rcslite`: RCS
    files, `RCS/<page>.md,v` beside each page, through the GNU RCS commands or
    in Python alone. `auto` goes by what is there: a SimpleRCS history (`srcs`),
    RCS files (`rcslite`), a git repository (`git`), and otherwise `srcs`."""

    rcs_dir: str = "RCS"
    """Name of the folder beside the pages that holds their RCS files, for
    `engine` `rcs` and `rcslite`. No page or attachment can be under a folder of
    this name. SimpleRCS has `history_dirname` instead."""

    default_author: str = "anonymous"
    """Who an edit is recorded as when nobody gave a name. `Name <mail>` also
    fills in the mail of a git commit, which is what GitHub matches an account
    by. Not a login: anyone who can reach the wiki can save as this person."""

    @field_validator("default_author")
    @classmethod
    def _default_author_must_be_a_usable_name(cls, value: str) -> str:
        # The limits `get_author()` puts on a name sent with a request.
        value = value.strip()
        if not value or len(value) > 200 or _has_control_character(value):
            raise ValueError("WIKI_DEFAULT_AUTHOR must be 1 to 200 characters on one line, e.g. 'Name <mail>'")
        return value

    plugin_dir: Path | None = None
    """Folder of this site's own plugins, on top of the built-in ones
    (`plugins.py`). Outside `root`: what is in there runs as part of the server,
    and `root` is what everyone who edits the wiki, or pushes to it, writes to."""

    theme_dir: Path | None = None
    """Folder of this site's own look: templates that replace the built-in ones
    of the same name, and `static/theme.css` (`templating.use_theme`). Outside
    `root` for the reason `plugin_dir` is: a template can run code."""

    @field_validator("plugin_dir", "theme_dir", mode="before")
    @classmethod
    def _blank_folder_is_none(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="after")
    def _code_folders_must_be_outside_root(self) -> "Settings":
        for field in ("plugin_dir", "theme_dir"):
            if (folder := getattr(self, field)) is None:
                continue
            folder, name = folder.expanduser().resolve(), f"WIKI_{field.upper()}"
            if not folder.is_dir():
                raise ValueError(f"{name}: no such folder: {folder}")
            if folder.is_relative_to(self.root.resolve()):
                raise ValueError(f"{name} must be outside WIKI_ROOT: whoever edits the wiki could run code here")
            setattr(self, field, folder)
        return self

    reconcile_on_startup: bool = False
    """Run one `reconcile()` sweep when the app starts.

    A sweep captures every live `.md` file that history doesn't know about
    as a real version (see `POST /reconcile`). Startup is the one moment
    when that is most likely to find something: while the app was down,
    nothing was capturing edits made in Obsidian or synced in from
    elsewhere, and nobody was serving the API that would have noticed.

    Default OFF, unlike `require_write_preconditions` below, because this
    one WRITES to a wiki nobody asked it to touch yet. A first sweep over a
    long-neglected vault can add a version to many pages at once, and that
    should be a decision someone makes with the `POST /reconcile` endpoint
    in front of them, not something a fresh `docker compose up` does on its
    own. Once an operator has seen what it does on their data, turning it
    on is the low-maintenance choice.

    Failures never block startup: a sweep is a repair, and refusing to
    serve the wiki because a repair didn't finish would turn a recoverable
    problem into an outage. Whatever it couldn't do is logged and left for
    the next sweep."""

    snapshot_stale_after_hours: int = 24
    """How long the vault may go without a successful snapshot before the wiki
    says so, in hours. `0` switches the AGE comparison off, and nothing else
    -- this used to say "turns the report off", which it never did; found
    auditing this in round 47. An active failure, a status file that has
    never recorded a success, and a failed restore check are each reported
    on their own branch (`snapshot_status.py`), all three alarming, whatever
    this value is. There is deliberately no value that silences the report:
    once the status file exists the tool IS installed, and from then on
    silence is treated as a problem rather than as consent (see
    `SnapshotStatus.alarming`).

    The wiki does not take the backup -- `tools/vault-snapshot/` does, on a
    timer, outside this process (see SPEC 9.5). The status file that tool
    leaves in `root` is read on every `GET /health` and every page render
    regardless of this setting; all this setting decides is the threshold
    at which "last backed up N hours ago" becomes a warning.

    That reporting exists because a backup job is watched by nobody: it
    succeeds quietly and fails quietly, so the wiki -- the thing already
    running, that someone already looks at -- is the only place a stopped
    backup reliably becomes visible. The check cannot live in the snapshot
    script itself; a wedged script cannot report that it is wedged.

    24h rather than something near the 15-minute snapshot interval: the
    problem being caught is "stopped for good", not "missed a tick", and a
    laptop asleep overnight must not produce a warning that teaches people to
    ignore the banner. A vault with no status file at all is reported as "not
    configured" and never warns -- most installs never set the tool up.

    A negative value is REJECTED rather than accepted, and that is the point
    of the validator below. `0` switches the age check off, so a negative
    silently switched it off too -- the reader compares an age against the
    threshold and nothing is ever older than a negative one. Someone typing
    `-1` means "always warn" or has fat-fingered a number; what they got was
    a banner that never fires again, on the one mechanism that exists to say
    a backup has stopped. SPEC
    9.6 records the identical shape in `VERIFY_EVERY_DAYS`, where a
    non-numeric value wedged the weekly restore proof permanently while every
    run kept reporting success.
    """

    @field_validator("mcp_token")
    @classmethod
    def _reject_blank_mcp_token(cls, value: str) -> str:
        # EMPTY is the documented "do not mount" state. Whitespace-only is
        # something else: it is truthy, so it mounts the write surface, and
        # the secret protecting it is a space. Nobody chooses that -- it comes
        # from a quoting slip or an expansion that produced only whitespace --
        # and the failure is silent in the worst direction: the endpoint
        # appears, and the operator believes their intended token is guarding
        # it. Rejected at startup rather than normalized to empty, because
        # quietly deciding what someone's secret was meant to be is how the
        # next surprise gets built.
        if value and not value.strip():
            msg = (
                "WIKI_MCP_TOKEN is set to whitespace only. Leave it unset to keep the MCP "
                "surface unmounted, or set a real token (see the README: openssl rand -hex 32)."
            )
            raise ValueError(msg)
        return value

    @field_validator("snapshot_stale_after_hours")
    @classmethod
    def _reject_negative_staleness(cls, value: int) -> int:
        if value < 0:
            msg = (
                f"WIKI_SNAPSHOT_STALE_AFTER_HOURS must be 0 or greater, got {value}. "
                "0 switches the age check off; a negative value would switch it off too, "
                "silently, which is the one failure this report exists to prevent."
            )
            raise ValueError(msg)
        return value

    require_write_preconditions: bool = True

    #: Whether `POST /assets` accepts attachment uploads from the browser.
    #:
    #: On, which REVERSES docs/SPEC.md §4.10 D11 ("v1에는 업로드를 넣지
    #: 않는다"). D11's stated reason was never tidiness -- it was that this
    #: HTTP surface has no authentication, so an upload route on it is an
    #: unauthenticated byte sink. That is still true and is why this setting
    #: exists at all.
    #:
    #: What changed is the comparison. `PUT /pages/{path}` has always been
    #: anonymous and takes up to `_MAX_CONTENT_BYTES`, so "anyone who can
    #: reach this app can put bytes in the vault" was already the posture; an
    #: upload bounded by `max_upload_bytes` and by the SERVING allowlist
    #: (`EMBEDDABLE_EXTENSIONS`, D5) is that same exposure in another content
    #: type, not a new one. The genuinely new risk was D10's -- an upload
    #: that overwrites an attachment destroys it with no history -- and that
    #: is designed out rather than accepted: `store_asset()` never
    #: overwrites.
    #:
    #: Turn it off (`WIKI_ALLOW_UPLOAD=false`) for a deployment where the
    #: port is reachable by anyone the vault is not meant to be writable by.
    #: The route then answers 403 and the editor does not offer the affordance
    #: at all, rather than offering one that fails.
    allow_upload: bool = True

    #: The largest attachment `POST /assets` will accept, in bytes.
    #:
    #: 25 MB, matching what GitHub accepts on an issue or PR attachment --
    #: chosen as a number people already have an intuition for rather than
    #: derived from anything here. For scale, every attachment in this
    #: project's own vault is tens of kilobytes.
    #:
    #: It bounds what one request can make this process hold, and unlike the
    #: preview cap it is honest about its unit: the body IS the file, so
    #: input bytes and stored bytes are the same quantity. What it does NOT
    #: bound is the vault's total size -- nothing here does, and §9.2's
    #: inventory measurement is the only thing watching that.
    max_upload_bytes: int = 25_000_000
    """Reject an unconditional PUT/DELETE that would destroy an existing page.

    On (the default), a write to a page that ALREADY EXISTS must carry
    `If-Match` (the version you read) or `If-None-Match` — otherwise it is
    rejected with 428 (RFC 6585 §3) rather than silently discarding whoever
    edited it in between. Creating a page that doesn't exist is unaffected:
    nothing can be lost on a fresh path.

    Default on, unlike the rest of this POC's permissive posture, because
    the failure it prevents is silent. A lost update leaves no error, no log
    line, and no trace in history that two people wrote — the loser simply
    finds their work gone later, with nothing to point at. The browser
    editor has sent preconditions since round 31 and the MCP surface cannot
    write without one, so on this deployment the default costs nothing.

    Turn it OFF for bulk import or migration, where blind upsert is the
    point and there is no concurrent editor to lose (this wiki's own
    linkBrain importer is exactly that shape). That is a deliberate,
    temporary act — which is the whole reason it is a setting rather than
    something a client can decide per-request by omitting a header.
    """

    log_level: str = "INFO"
    """The level at which this process — and everything it imports — writes to stderr.

    This is the ROOT logger's level, not `moziwiki`'s: `main.py` hands it to a
    single `logging.basicConfig()` at import time, which is the only thing in
    this deployment that configures logging at all (uvicorn's default
    `LOGGING_CONFIG` declares `uvicorn*` and nothing else, so the root logger
    it leaves behind has no handlers and sits at WARNING). Being root-level is
    the deliberate trade and it has a measured cost: at INFO, libraries speak
    too. Measured against a real `uvicorn moziwiki.main:app`, the whole of it
    today is `mcp.server.streamable_http_manager`: two lines per process
    (manager started, shutting down) plus one per MCP session opened. uvicorn's
    own request lines are NOT duplicated -- its loggers declare
    `propagate: false`. Nor does `--reload` add `watchfiles` lines, measured:
    uvicorn's reloader is the PARENT process and never imports this module, so
    nothing configures ITS root logger and `watchfiles.main`'s "N changes
    detected" goes nowhere.

    It is a `Settings` field rather than a bare `os.environ` read for two
    reasons. First, `Settings` reads the `.env` file (`WIKI_ENV_FILE`) and
    `os.environ` reads only the environment, so making this a field is what
    keeps the line in `.env.example` from being a lie. Second, it is validated
    at import time with everything else, so a bad value crashes the process
    with pydantic's error instead of being discovered later.

    INFO is the default because SPEC §4.5's fifth residual has exactly one
    mitigation and it is an INFO line: an external writer that pauses between
    chunks cannot be blocked or warned about, so a successful capture states
    what it committed and leaves the judgement to whoever reads the log. Set
    this above INFO and that mitigation is off. WARNING is not the default for
    the reason the capture code gives at the log call itself — a warning on
    every capture fires on every honest Obsidian edit, which is this
    storage's supported workflow.
    """

    @field_validator("log_level")
    @classmethod
    def _reject_unknown_log_level(cls, value: str) -> str:
        # `logging` will not do this for us. `getLevelName("INFOO")` does not
        # raise -- it returns the STRING "Level INFOO", and `basicConfig`
        # accepts it, producing a level no record can ever match: every log
        # line in the process disappears, silently, and the process starts up
        # looking healthy. That is the same failure shape as
        # `_reject_negative_staleness` above (a value that reads like a
        # setting and lands as an off switch), on the one mechanism SPEC
        # §4.5's fifth residual has left. So the accepted set is enumerated.
        normalized = value.strip().upper()
        if normalized not in _LOG_LEVELS:
            msg = f"WIKI_LOG_LEVEL must be one of CRITICAL/ERROR/WARNING/INFO/DEBUG, got {value!r}."
            raise ValueError(msg)
        return normalized

    mcp_allowed_hosts: str = ""
    """Comma-separated `Host` values the MCP endpoint accepts, or empty for any.

    The MCP SDK turns on DNS-rebinding protection automatically whenever
    `streamable_http_app()` is built with its default `host="127.0.0.1"`,
    allowing only `127.0.0.1:*` / `localhost:*` / `[::1]:*`. That default is
    right for the case it was written for -- an MCP server on a developer's
    laptop, where a malicious page in that developer's browser really can
    aim requests at localhost -- and wrong for this one: served at
    `wiki.example.internal`, EVERY request would be answered 421 Misdirected
    Request. Found by the end-to-end test in tests/test_mcp_server.py; a
    smoke test that connects to 127.0.0.1 cannot see it, which is precisely
    why that test exists.

    Empty (the default) turns the Host check off and leaves
    `BearerTokenMiddleware` as the gate. That is not a downgrade for the
    attack the check exists to stop: DNS rebinding works because a browser
    will send a request the attacker cannot read the response to -- and this
    endpoint answers 401 to anything without the bearer token, which a
    cross-origin page has no way to obtain. The token is checked first, in
    front of the mounted app.

    Set it (`WIKI_MCP_ALLOWED_HOSTS=wiki.example.internal,wiki.example.internal:8000`)
    to add the check back as defense in depth. A `:*` suffix wildcards the
    port, matching the SDK's own pattern syntax; entries are matched exactly
    otherwise, so list the port-bearing form too if clients use one.
    """

    mcp_token: str = ""
    """Shared bearer token gating the MCP endpoint (`/mcp`), for AI agents
    writing to this wiki (`moziwiki/mcp_server.py`).

    Empty (the default) means the MCP app is not mounted AT ALL — not
    mounted-but-open. That asymmetry with the rest of this app is
    deliberate: the HTTP API is POC-scope and knowingly unauthenticated
    (GPC-188, `X-Wiki-Author` trusted as-is), but it is also already
    deployed and understood as such. The MCP surface is new, is reachable
    by any agent that finds the port, and exists specifically to be
    written to — so it fails closed rather than inheriting "no auth yet"
    by default. Setting this is the deliberate act of turning it on."""

    def __init__(self, **kwargs: Any) -> None:
        # Records which field names the caller explicitly passed, for
        # `_no_unrecognized_wiki_env_vars` below to read once it runs
        # (during `super().__init__()`, via `model_validator(mode="after")`)
        # -- see that validator's own docstring for why. Must be set via a
        # ContextVar BEFORE calling `super().__init__()`, not a normal
        # instance/private attribute set afterward: pydantic runs every
        # `model_validator` (including this class's own) *during*
        # `BaseModel.__init__`, and a `PrivateAttr` doesn't durably hold a
        # value assigned before `super().__init__()` runs -- pydantic
        # (re-)initializes private attributes as part of that same call,
        # so anything set beforehand is gone by the time a validator could
        # read it (confirmed empirically while building this fix).
        token = _explicit_init_fields.set(frozenset(kwargs))
        try:
            super().__init__(**kwargs)
        finally:
            _explicit_init_fields.reset(token)

    @field_validator("root", mode="before")
    @classmethod
    def _root_must_not_be_empty(cls, value: object) -> object:
        # mode="before", not the (default) "after": by the time an "after"
        # validator would see it, pydantic has already coerced the raw env
        # var string to a Path -- and Path("") immediately normalizes to
        # Path(".") at construction time (confirmed directly: str(Path(""))
        # == "."), so an emptiness check on the coerced value can never
        # trigger; it has to inspect the raw string first.
        #
        # Path(".").resolve() == the process's cwd. Found auditing this: an
        # empty/unset-but-present env var (a blank .env line,
        # `WIKI_ROOT=${VAR:-}` with VAR unset, a systemd EnvironmentFile
        # quirk) silently turned "wherever the process happened to be
        # launched from" into the wiki root -- verified end-to-end: an
        # unrelated .md file sitting in cwd got listed by GET /pages and
        # silently overwritten by a PUT to that same path. No error, no
        # log, nothing short of noticing the wrong content would reveal it.
        # Rejecting it here, at config-validation time (same layer
        # history_dirname's own validator already guards a comparable
        # footgun at), turns that into a clear startup failure instead of
        # silent data corruption.
        # `isinstance(value, (str, Path))`, not just `str` -- found
        # auditing this in round 23. `root`'s declared type IS `Path`, so
        # constructing this model directly with an already-built `Path`
        # instance (not sourced from an env-var string) is the ordinary,
        # type-correct way to use it -- this repo's own test suite does
        # exactly that (tests/conftest.py's `client` fixture:
        # `Settings(root=tmp_path / "wiki", ...)`) -- but both this
        # emptiness check and the whitespace-stripping fix below used to
        # silently no-op for a `Path` value, since `isinstance(Path(...),
        # str)` is always False. Only the WHITESPACE half is actually
        # fixable here, though: `WIKI_ROOT=Path(" /tmp/has-space ")`
        # (leading/trailing whitespace baked into a Path's own string) is
        # real, recoverable data this validator can still see and strip.
        # An originally-EMPTY `Path("")`, by contrast, is NOT recoverable
        # here no matter what this validator checks: `pathlib.Path`'s own
        # `__new__` unconditionally collapses `Path("")` to `Path(".")`
        # the instant it's constructed -- a language-level fact, not
        # something a pydantic validator (before or after) can intercept
        # -- so by the time ANY validator sees the value, "the caller
        # passed a Path built from an empty string" and "the caller
        # deliberately passed `Path(".")`" are already the same,
        # indistinguishable object. The real runtime entrypoint
        # (`get_settings()` -> bare `Settings()`, sourced purely from
        # env-var strings via pydantic-settings) is unaffected either way
        # -- pydantic-settings' env source always hands this validator a
        # raw string, never a pre-built `Path`, so the original round-6
        # protection this whole check exists for still fully applies
        # there; this gap only matters for a caller directly constructing
        # `Settings(root=Path(...))` in code.
        text = str(value) if isinstance(value, Path) else value
        if isinstance(text, str) and not text.strip():
            raise ValueError(
                "root must not be empty -- an empty WIKI_ROOT resolves to the process's "
                "current working directory, silently exposing and overwriting whatever "
                "unrelated files happen to be there",
            )
        # Found auditing this in round 32 -- see `_has_control_character`'s own
        # docstring for the full failure chain (silent, wiki-wide, permanent
        # history loss plus an information leak into every ETag/version).
        if isinstance(text, str) and _has_control_character(text):
            raise ValueError(
                f"root ({text!r}) must not contain control characters (e.g. an embedded "
                "newline) -- this silently defeats SimpleRCS's own path-vs-content detection "
                "heuristic, permanently discarding all page history and leaking internal "
                "filesystem/history data into every ETag/version field -- see "
                "_has_control_character's docstring for the full explanation",
            )
        # Returns the STRIPPED string (not the raw `value` the emptiness
        # check above just validated), for the same reason `Path` doesn't
        # do this on its own: `Path` performs no whitespace trimming at
        # all, so `WIKI_ROOT="/data/wiki "` (a trailing space) used to
        # silently become a directory literally named "wiki " -- distinct
        # from the intended "wiki" -- with no error, no log, nothing short
        # of noticing the misplaced directory on disk (found auditing this
        # in round 14). Leading/trailing whitespace on an env var is a
        # realistic authoring artifact, not a contrived input -- a blank
        # line or trailing space left in a `.env` file, a systemd
        # `EnvironmentFile=`, a Docker/Kubernetes env block, or a
        # copy-paste from documentation/chat that preserves trailing
        # whitespace -- the same realistic-mistake category as the
        # already-fixed empty-string (this validator) and tilde-expansion
        # (`_expand_root_tilde` below) cases.
        return text.strip() if isinstance(text, str) else value

    @field_validator("root", mode="after")
    @classmethod
    def _expand_root_tilde(cls, value: Path) -> Path:
        # `pathlib.Path` does NOT perform shell-style `~` expansion on its
        # own -- confirmed directly: `Path('~/wiki_data').resolve()` returns
        # `<cwd>/~/wiki_data`, a literal directory named `~`, not the home
        # directory -- and nothing downstream (LocalFileStorage.__init__'s
        # own `self.root.resolve()`) does it either. `WIKI_ROOT=~/wiki_data`
        # is a realistic value to set, not a contrived one: it's commonly
        # written this way in systemd `Environment=`/`EnvironmentFile=`
        # directives, Docker/Kubernetes env blocks, or `.env` files consumed
        # by pydantic-settings -- none of which perform tilde expansion
        # (only an interactive login shell does, and even then only when
        # unquoted). The failure mode is silent in the worst way: this
        # class's own `_root_must_not_be_empty` validator only rejects a
        # blank string, so `~/wiki_data` passes cleanly, the app starts,
        # and `_check_root_is_usable()`/`list_page_paths()` (storage/
        # local.py) see a directory that simply doesn't exist yet and treat
        # it as a legitimately-empty fresh wiki (the normal, supported
        # first-run state) rather than erroring -- so an operator who
        # intended to point at their home directory instead silently gets a
        # brand-new empty wiki rooted at `./~/wiki_data`, with their real
        # content under `$HOME/wiki_data` invisible, and nothing in logs or
        # responses indicating the root wasn't expanded as expected (found
        # auditing this in round 12). `mode="after"` (not "before", the way
        # the emptiness check above works) because `Path.expanduser()` is a
        # `Path` method -- this runs once pydantic has already coerced the
        # raw env var string to a `Path`, rather than needing to duplicate
        # that coercion by hand on a raw string.
        #
        # Wrapped in try/except RuntimeError -- found auditing this in
        # round 28. `Path.expanduser()` calls `os.path.expanduser()`
        # internally, which -- when `WIKI_ROOT` starts with `~` and `HOME`
        # is unset -- falls back to `pwd.getpwuid(os.getuid()).pw_dir`. If
        # the running UID has no entry in the password database (the
        # well-known "arbitrary non-root UID" container pattern: OpenShift
        # restricted SCCs, or any minimal/scratch-based image running as a
        # numeric UID with no matching `/etc/passwd` row -- a real
        # deployment shape, not a contrived one, for a containerized app
        # like this), `posixpath.expanduser()` itself catches that
        # `KeyError` and returns the path unchanged (still tilde-prefixed)
        # -- but `pathlib.Path.expanduser()` then sees the still-`~`-
        # prefixed result and explicitly raises `RuntimeError("Could not
        # determine home directory.")` instead. pydantic v2 only converts
        # `ValueError`/`TypeError`/`AssertionError` raised inside a
        # validator into its own clean `ValidationError` -- every OTHER
        # exception type (including `RuntimeError`) propagates unmodified.
        # Since `main.py` calls `get_settings()` eagerly at import time
        # SPECIFICALLY so a bad `WIKI_ROOT` produces "pydantic's own clear
        # error instead" of a crash (per that file's own comments), this
        # exact combination used to crash the entire app at import with a
        # bare, context-free `RuntimeError` that never even mentions
        # `WIKI_ROOT` or the offending value -- unlike every sibling
        # validator in this class, deliberately written to give an
        # actionable, field-specific message. Re-raising as `ValueError`
        # here restores that same guarantee for this one, narrow case.
        #
        # Two DISTINCT causes collapse into the exact same generic
        # `RuntimeError("Could not determine home directory.")` here --
        # found auditing this in round 31. `posixpath.expanduser()` (which
        # `Path.expanduser()` calls internally) handles `~/...` (bare
        # tilde -- current user's home) and `~someuser/...` (a NAMED
        # user's home) via two entirely different lookups:
        #   - `~/...`: only reached when `HOME` is unset, falls back to
        #     `pwd.getpwuid(os.getuid())` -- the "current UID has no
        #     /etc/passwd entry" case this comment already described above.
        #   - `~someuser/...`: ALWAYS does `pwd.getpwnam("someuser")`,
        #     completely independent of whether `HOME` is set -- this
        #     fails when "someuser" simply doesn't exist on the system (a
        #     typo, or a path copied from a different machine), which has
        #     nothing to do with HOME or the process's own UID at all.
        # Both failures return the tilde-prefixed path unchanged, which is
        # what makes `Path.expanduser()` raise the same generic
        # `RuntimeError` for either -- the exception itself carries no
        # information about which case actually happened. The OLD message
        # here unconditionally blamed "HOME is unset and the current user
        # has no matching /etc/passwd entry," which is simply FALSE for a
        # `~someuser/...` value: HOME may well be set, and the process's
        # own UID may have a perfectly normal /etc/passwd entry -- the
        # only thing wrong is that "someuser" isn't a real account. An
        # operator debugging `WIKI_ROOT=~ops/wiki_data` (say, a leftover
        # from a decommissioned service account) would be sent looking at
        # entirely the wrong thing. Distinguished here by inspecting the
        # ORIGINAL value's first path segment (the exception itself can't
        # tell us) -- a bare `~` segment is the HOME-lookup path, anything
        # longer (`~someuser`) is the named-user-lookup path.
        try:
            return value.expanduser()
        except RuntimeError as exc:
            first_segment = value.parts[0] if value.parts else str(value)
            if first_segment == "~":
                raise ValueError(
                    f"root ({value!r}) starts with '~' but its home directory could not be "
                    "determined -- HOME is unset and the current user has no matching "
                    "/etc/passwd entry (a common container 'arbitrary UID' deployment shape) -- "
                    "set WIKI_ROOT to an absolute path instead of a '~'-relative one",
                ) from exc
            username = first_segment[1:]
            raise ValueError(
                f"root ({value!r}) starts with '~{username}' but no such user exists -- "
                f"{username!r} has no matching /etc/passwd entry on this system (independent of "
                "whether HOME is set) -- set WIKI_ROOT to an absolute path instead of a "
                "'~'-relative one",
            ) from exc

    @field_validator("rcs_dir")
    @classmethod
    def _rcs_dir_must_be_one_folder_name(cls, value: str) -> str:
        value = value.strip()
        if value in ("", ".", "..") or "/" in value or _has_control_character(value):
            raise ValueError(f"rcs_dir ({value!r}) must be the name of one folder, e.g. 'RCS' or '.rcs'")
        return value

    @field_validator("history_dirname")
    @classmethod
    def _history_dirname_must_be_a_single_hidden_segment(cls, value: str) -> str:
        # LocalFileStorage._normalize_rel_path only ever rejects page path
        # segments that start with '.', on the assumption that history_dirname
        # is one of them (that's what keeps a page from ever aliasing into the
        # history tree — see local.py's list_pages() exclusion filter). A
        # dirname that doesn't start with '.', or that isn't a single path
        # segment, would silently break that assumption instead of failing
        # loudly, so reject it here at config-load time.
        #
        # Stripped first, same reasoning as `root`'s own fix just above:
        # `WIKI_HISTORY_DIRNAME=".srcs "` (trailing space) used to pass
        # every check here unmodified and silently create a ".srcs "
        # directory distinct from the conventional ".srcs" -- even harder
        # to notice than the `root` case since both render identically in
        # most terminal/file-manager views (found auditing this in
        # round 14). Validating (and returning) the stripped value, not
        # the raw one, closes this the same way.
        value = value.strip()
        # Found auditing this in round 32 -- an embedded control character
        # (e.g. '.sr\ncs') survives `.strip()` (that only trims the ends)
        # and every check below unchanged, since none of them scan for it.
        # See `_has_control_character`'s own docstring for the full,
        # severe failure chain this causes (silent, permanent, wiki-wide
        # history loss plus an information leak into every ETag/version).
        if _has_control_character(value):
            raise ValueError(
                f"history_dirname ({value!r}) must not contain control characters (e.g. an "
                "embedded newline) -- same reasoning as root's own check above -- see "
                "_has_control_character's docstring for the full explanation",
            )
        if not value.startswith(".") or "/" in value or value in (".", ".."):
            raise ValueError("history_dirname must be a single hidden path segment, e.g. '.srcs'")
        return value

    @model_validator(mode="after")
    def _history_path_prefix_must_not_look_like_rcs_content(self) -> "Settings":
        # Found auditing this in round 33 -- the OTHER half of the exact
        # SimpleRCS path-vs-content heuristic round 32's
        # `_has_control_character` already guarded the '\n' half of (see
        # that function's own docstring for the full failure chain --
        # silent, permanent, wiki-wide history loss plus an information
        # leak into every ETag/version). SimpleRCS.__init__ decides
        # whether a `str` argument is a file path to open or literal RCS
        # content to parse in-memory via (simple_rcs/simple_rcs.py):
        # `if os.path.exists(p) or (not p.startswith(("@", "ver", "#"))
        # and "\n" not in p): # assume file path ... else: # treat as raw
        # content`. For a BRAND-NEW page (the only case where
        # `os.path.exists()` is False), everything hinges on whether the
        # composed history-file path string happens to start with '@',
        # 'ver', or '#' -- which is entirely determined by `root` and
        # `history_dirname` (a page's own relative path is always
        # appended AFTER them, so it can never change the STRING'S
        # leading characters). `history_dirname` can never trigger this
        # alone (its own validator above already requires it to start
        # with '.'), but a perfectly ordinary, non-malicious RELATIVE
        # `root` can -- this class's own default (`Path("./wiki_data")`)
        # is itself relative, so a relative `WIKI_ROOT` is the documented,
        # supported norm, not a contrived setup. `WIKI_ROOT=version_notes`
        # (or 'versions', 'ver-history', '@team-wiki', '#shared-notes' --
        # all plausible operator-chosen directory names) makes
        # `str(root / history_dirname / "<page>.srcs")` start with "ver"/
        # "@"/"#", so SimpleRCS never creates a real `.srcs` file at all:
        # history is silently, permanently lost for the life of the
        # process, the returned "version" is contaminated with the
        # server's own path plus raw internal RCS block text (embedded
        # verbatim into the public `ETag` response header), and -- since
        # that corrupted version string contains a literal newline --
        # uvicorn's own header serialization can crash outright
        # (`RuntimeError: Invalid HTTP header value`), tearing the
        # connection down AFTER the live `.md` file was already durably
        # written, leaving the client with no way to know the write
        # actually succeeded. Checked against `root / history_dirname`
        # WITHOUT a page path appended -- sufficient and exact, since any
        # relpath appended afterward can only ever extend, never change,
        # this prefix.
        composed = str(self.root / self.history_dirname)
        if composed.startswith(("@", "ver", "#")):
            raise ValueError(
                f"root ({self.root!r}) combined with history_dirname ({self.history_dirname!r}) "
                f"produces a history-file path ({composed!r}) that starts with '@', 'ver', or "
                "'#' -- SimpleRCS's own constructor (see simple_rcs.py) treats any such "
                "nonexistent path string as literal content to parse instead of a file path to "
                "create, silently and permanently discarding all page history -- use an "
                "absolute WIKI_ROOT, or a relative one that doesn't start with '@', 'ver', or "
                "'#', to avoid this",
            )
        return self

    @model_validator(mode="after")
    def _no_unrecognized_wiki_env_vars(self) -> "Settings":
        # Found auditing this in round 26: pydantic-settings' default
        # policy for an environment-sourced variable it doesn't recognize
        # is to silently ignore it -- NOT the same thing as
        # `extra="forbid"` on a plain BaseModel, which rejects unrecognized
        # keys in an already-*parsed* input dict. Verified directly: even
        # explicitly setting `extra="forbid"` here does NOT make
        # pydantic-settings' `EnvSettingsSource` raise on an unmatched
        # process env var; a real `os.environ` entry with no matching field
        # is simply never surfaced to any validator via the normal
        # field-by-field path, `extra=` notwithstanding. That is the whole
        # reason this validator exists, and why no `extra=` value could
        # replace it.
        #
        # The round-26 wording went further and said `model_config` had no
        # `extra=` at all and that this app configured no dotenv source, so
        # `extra=` had nothing to act on -- found auditing this in round
        # 47, both stopped being true when `env_file` and `extra="ignore"`
        # landed together (see `model_config` above, and the comment there
        # for why `extra="ignore"` is REQUIRED rather than a preference).
        # `extra=` does reach a `DotEnvSettingsSource`, this app always has
        # one, and this validator reads that same `env_file` below -- which
        # is how a typo in `.env` gets flagged exactly like one in the
        # environment. Only the sentence above survives: no `extra=`
        # setting turns an unmatched PROCESS env var into something a
        # validator ever sees.
        #
        # Every OTHER validator in this class exists specifically to turn a
        # silent, realistic misconfiguration into a loud startup failure
        # (`main.py` even calls `get_settings()` eagerly at import time for
        # exactly that reason) -- but none of them can catch THIS class of
        # mistake, since they only ever see a *value* pydantic already
        # decided belongs to a known field. A misspelled/wrong-cased
        # variable name (`WIKI_ROOT_DIR` instead of `WIKI_ROOT`, a very
        # plausible typo) was accepted with zero warning: `root` silently
        # fell back to its hardcoded default (`./wiki_data`), the app
        # started up healthy, `/health` returned 200, and every read/write
        # operated against the wrong directory -- the exact same "wrong
        # directory silently used" failure mode the round-6 empty-root fix
        # was built to prevent, just reached via a typo instead of a blank
        # value.
        #
        # The round-26 version of this validator (git blame) closed that
        # gap too bluntly: it scanned the ENTIRE real `os.environ` for
        # anything `WIKI_`-prefixed and rejected the whole `Settings`
        # construction if it wasn't an exact match for a known field --
        # found auditing this in round 27, that's overbroad in two
        # different ways:
        #
        # 1. It read raw `os.environ` unconditionally, never what the
        #    CALLER actually passed to `__init__`. A caller supplying
        #    every field explicitly never consults the environment for
        #    anything, yet still crashed if some UNRELATED `WIKI_`-
        #    prefixed variable merely happened to exist in the process
        #    environment -- a false failure with nothing to do with what
        #    was actually being constructed.
        # 2. Even for the real env-sourced path (bare `Settings()` via
        #    `get_settings()`), it could not distinguish "a typo of one of
        #    THIS app's own fields" from "a completely unrelated variable
        #    that happens to share the `WIKI_` prefix" -- a secret-manager-
        #    injected token, another internal tool's config, CI/container
        #    orchestration metadata, all realistic in a real deployment.
        #    Since `main.py` calls `get_settings()` eagerly at import time,
        #    ANY such variable crashed the entire process outright, not a
        #    scoped, ignorable error -- a disproportionate blast radius for
        #    a variable this app was never going to read in the first
        #    place.
        #
        # Both are fixed here: (1) this validator now skips entirely when
        # `_explicit_init_fields` (set by `__init__` above, from a
        # ContextVar so it reflects exactly what THIS construction's
        # caller passed) already covers every field this model declares --
        # env sourcing wasn't consulted for anything in that case, so
        # there's nothing here to warn about. (2) rather than flagging
        # every unrecognized `WIKI_`-prefixed key, `difflib.get_close_matches()`
        # (stdlib, no new dependency) is used to flag only keys that are a
        # plausible NEAR-typo of a real field's env-var name -- close
        # enough in spelling that an operator likely meant the real one
        # (`WIKI_ROOT_DIR`/`WIKI_ROOT_PATH`/`WIKI_ROO` -> `WIKI_ROOT`,
        # `WIKI_HISTORY_DRNAME` -> `WIKI_HISTORY_DIRNAME`), while a
        # genuinely unrelated variable (`WIKI_UNRELATED_TOOL_TOKEN`,
        # `WIKI_SECRET_KEY`) has nothing close enough to match and is
        # correctly left alone -- verified directly against the exact
        # examples above. `case_sensitive` is left at pydantic-settings'
        # own default (False), so matching (both the "known field" set and
        # the fuzzy comparison) is case-insensitive too, matching how the
        # real env source itself matches variable names to fields.
        prefix = self.model_config.get("env_prefix", "")
        if not prefix:
            return self
        known = {(prefix + name).upper() for name in type(self).model_fields}
        # `(prefix + name).upper()`, not bare `name.upper()` -- found
        # auditing this in round 29: `_explicit_init_fields` holds BARE
        # field names (`__init__` above populates it straight from
        # `frozenset(kwargs)`, e.g. `{"root", "history_dirname"}`), while
        # `known` (just above) holds ENV-PREFIXED names (`{"WIKI_ROOT",
        # "WIKI_HISTORY_DIRNAME"}`). Comparing a prefixed set against an
        # unprefixed one via `<=` can never be True as long as `prefix` is
        # non-empty (which it always is here) -- so this whole "skip when
        # every field was passed explicitly" branch, the entire point of
        # the `_explicit_init_fields` ContextVar plumbing in `__init__`
        # above, was dead code that could never actually fire. Every
        # explicit-kwargs call kept falling through to the real
        # `os.environ` scan below regardless, and could still raise a
        # spurious `ValidationError` from an ambient `WIKI_*` env var that
        # was never consulted for that construction at all -- precisely the
        # false-positive this branch was supposedly already fixed to
        # prevent.
        #
        # "Every field" means EVERY field, and the round-29 wording named
        # this repo's own tests/conftest.py `client` fixture as the caller
        # being protected, which it is not -- found auditing this in round
        # 47. `known` covers all seven declared fields, so a fixture
        # passing two of them falls through to the scan and still logs the
        # warning; the only construction in the repo that clears this gate
        # is `test_explicit_kwargs_skip_actually_fires_even_for_a_near_typo_env_var`,
        # which passes all seven on purpose. Deliberately not widened to
        # "some fields were passed": the gate asks whether this
        # construction read anything from the environment, and a partly-
        # explicit one demonstrably did -- every field it did NOT pass came
        # from there, so a near-typo `WIKI_*` variable is exactly as
        # plausibly meant for one of those as it is on the bare-`Settings()`
        # path. Since round 30 the residual cost is a logged WARNING, not a
        # failed construction.
        #
        # Downgraded from a raised `ValueError` (which pydantic turns into
        # a hard `ValidationError`, crashing the whole process via
        # `main.py`'s eager `get_settings()` call) to a logged WARNING --
        # found auditing this in round 30: `difflib.get_close_matches()`'s
        # fuzzy match is a purely SYNTACTIC signal (edit-distance-style
        # similarity), and there is no syntactic way to distinguish "an
        # operator's typo of `WIKI_ROOT`, redundantly suffixed" from "a
        # legitimately distinct, deliberately-named FUTURE setting that
        # simply extends the same prefix" -- `WIKI_ROOT_DIR` (this
        # validator's own motivating round-26 typo example) and
        # `WIKI_ROOT_URL`/`WIKI_ROOT_CA_CERT` (perfectly reasonable names
        # for a real, unrelated future config knob, or an unrelated
        # variable injected by a secret-manager/sidecar that happens to
        # share this app's prefix) are STRUCTURALLY IDENTICAL to each
        # other -- both are "WIKI_ROOT" plus an extra suffix -- so no
        # cutoff value, and no alternative string-similarity heuristic,
        # can ever separate the two classes without also mis-classifying
        # the other. This is a genuinely undecidable question from the
        # variable NAME alone; only a human operator, reading the actual
        # deployment's own intent, can resolve it. Given that, hard-
        # failing the entire application at import time on a purely
        # syntactic heuristic that provably has real false positives is a
        # disproportionate blast radius -- a WARNING still surfaces the
        # exact same actionable information (which env var, which known
        # field it resembles) for an operator to notice and fix if it
        # really was a typo, without taking the whole process down for
        # what might just as easily be a legitimate, unrelated variable.
        if known <= {(prefix + name).upper() for name in _explicit_init_fields.get()}:
            return self  # every field was explicitly supplied -- env was never consulted
        # `os.environ` UNION the `.env` file -- a typo is a typo wherever
        # it was written, and `.env` is the more likely place for one
        # (nothing echoes it back, and a shell at least tab-completes).
        # Read here rather than reusing pydantic-settings' own parse: by
        # the time a validator runs, that machinery has already discarded
        # every key it didn't recognize, which is exactly the set this
        # wants to look at.
        candidates = sorted(set(os.environ) | set(_dotenv_keys(self.model_config.get("env_file"))))
        # `WIKI_ENV_FILE` is excluded by name: it is a real, documented
        # variable this app reads (see model_config above), just not a
        # FIELD -- so the fuzzy match below, which only knows about fields,
        # would flag the app's own supported configuration as a typo.
        candidates = sorted(
            key for key in candidates if key.upper().startswith(prefix.upper()) and key.upper() != "WIKI_ENV_FILE"
        )
        likely_typos = sorted(
            key
            for key in candidates
            if key.upper() not in known and difflib.get_close_matches(key.upper(), known, n=1, cutoff=0.6)
        )
        if likely_typos:
            logger.warning(
                "environment variable(s) that look like a typo of a real setting: %s -- check for a typo "
                "(this app recognizes: %s); if this is intentional (e.g. a new, unrelated variable that "
                "happens to share this prefix), this warning is safe to ignore",
                ", ".join(likely_typos),
                ", ".join(sorted(known)),
            )
        return self


@lru_cache
def get_settings() -> Settings:
    """Cached settings accessor, used as a FastAPI dependency.

    Tests override this via `app.dependency_overrides[get_settings]` rather
    than mutating env vars, so the cache never leaks state between tests.
    """
    return Settings()
