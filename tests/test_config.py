"""Direct tests for Settings validation (GPC-188 review findings)."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from wiki_api.config import Settings


def test_default_history_dirname_is_accepted() -> None:
    Settings()


@pytest.mark.parametrize("bad_dirname", ["shared", "", ".", "..", ".srcs/nested"])
def test_non_hidden_history_dirname_is_rejected(bad_dirname: str) -> None:
    """A non-dot-prefixed (or multi-segment) history_dirname would silently
    break _normalize_rel_path's 'segments starting with . are reserved for
    history_dirname' assumption -- and list_pages()'s exclusion filter --
    letting ordinary pages alias into the 'reserved' directory and vanish
    from GET /pages. Reject it at config-load time instead."""
    with pytest.raises(ValidationError):
        Settings(history_dirname=bad_dirname)


def test_empty_root_is_rejected() -> None:
    """Regression test for a confirmed round-6 audit finding: an empty
    WIKI_ROOT used to pass validation silently (pydantic coerces
    Path("") to Path(".") at construction time, so an "after"-mode
    emptiness check on the coerced value could never fire -- this needs a
    mode="before" validator inspecting the raw string). Path(".").resolve()
    is the process's current working directory -- an empty/unset-but-
    present WIKI_ROOT (blank .env line, an unset shell var substitution,
    etc.) would silently turn cwd into the wiki root, exposing and
    letting writes overwrite whatever unrelated files happen to be there."""
    with pytest.raises(ValidationError):
        Settings(root="")


def test_non_empty_root_is_accepted() -> None:
    Settings(root="./somewhere")


def test_root_with_leading_tilde_is_expanded_to_home_directory() -> None:
    """Regression test for a confirmed round-12 audit finding: `pathlib.Path`
    does not perform shell-style `~` expansion on its own (confirmed
    directly: `Path('~/wiki_data').resolve()` returns `<cwd>/~/wiki_data`, a
    literal directory named `~`, not the home directory) -- neither
    `Settings` nor `LocalFileStorage` ever called `.expanduser()`, so a
    perfectly realistic `WIKI_ROOT=~/wiki_data` (common in systemd
    Environment=/.env files, none of which perform tilde expansion the way
    an interactive shell does) silently resolved to a brand-new empty wiki
    under `./~/wiki_data` instead of the operator's actual home-directory
    vault, with no error anywhere."""
    settings = Settings(root="~/wiki_data")
    assert settings.root == Path("~/wiki_data").expanduser()
    assert "~" not in settings.root.parts


def test_root_without_tilde_is_unaffected_by_expansion_fix() -> None:
    """Regression guard: the expanduser() fix above must not touch a
    perfectly ordinary relative/absolute root that never had a `~` in it."""
    assert Settings(root="./somewhere").root == Path("./somewhere")


def test_root_with_incidental_whitespace_is_stripped() -> None:
    """Regression test for a confirmed major round-14 audit finding:
    `_root_must_not_be_empty` stripped the value only to TEST for
    emptiness, then returned the raw, unstripped string -- `Path` performs
    no whitespace trimming of its own, so a trailing/leading space (a
    realistic .env-file/systemd-EnvironmentFile/copy-paste artifact, not a
    contrived input) silently became part of the directory name instead
    of being trimmed."""
    assert Settings(root="/data/wiki ").root == Path("/data/wiki")
    assert Settings(root=" /data/wiki").root == Path("/data/wiki")


def test_history_dirname_with_incidental_whitespace_is_stripped() -> None:
    """Regression test for the sibling gap the same finding identified:
    history_dirname had no whitespace handling at all, so
    WIKI_HISTORY_DIRNAME=".srcs " (trailing space) silently created a
    distinct ".srcs " directory -- even harder to notice than the root
    case since both render identically in most terminal/file-manager
    views."""
    assert Settings(history_dirname=".srcs ").history_dirname == ".srcs"


def test_history_dirname_of_only_whitespace_is_still_rejected() -> None:
    """Regression guard: stripping first must not let a whitespace-only
    history_dirname sneak past the existing startswith('.') validation --
    it should still fail the same way an empty string already did."""
    with pytest.raises(ValidationError):
        Settings(history_dirname="   ")


def test_root_as_a_path_object_with_incidental_whitespace_is_still_stripped() -> None:
    """Regression test for a confirmed major round-23 audit finding:
    `_root_must_not_be_empty`'s whitespace-stripping fix (round 14, see
    test_root_with_incidental_whitespace_is_stripped above) was gated
    behind `isinstance(value, str)` -- so it silently no-op'd whenever
    `root` was constructed as an already-built `pathlib.Path` instead of a
    raw string, since a `Path` is never `isinstance(..., str)`. `root`'s
    declared type IS `Path`, so this is the ordinary, type-correct way to
    construct this model for any caller not specifically sourcing from an
    env-var string -- this repo's own tests/conftest.py `client` fixture
    already does exactly this (`Settings(root=tmp_path / "wiki", ...)`)."""
    assert Settings(root=Path(" /data/has-space ")).root == Path("/data/has-space")


def test_root_as_an_empty_path_object_is_not_recoverably_rejectable() -> None:
    """Pinning test, not a regression guard: unlike the whitespace case
    above, an ALREADY-CONSTRUCTED `Path("")` cannot be caught by any
    validator (before or after) no matter what it checks -- `pathlib.Path`
    itself unconditionally collapses `Path("")` to `Path(".")` the instant
    it's constructed, before any pydantic validator ever sees the value,
    so "the caller passed a Path built from an empty string" and "the
    caller deliberately passed Path(\".\")" are already the same,
    indistinguishable object by the time this class's own
    `_root_must_not_be_empty` validator runs. The real runtime entrypoint
    (`get_settings()` -> bare `Settings()`, sourced purely from env-var
    STRINGS via pydantic-settings) is unaffected either way -- pydantic-
    settings' env source always hands this validator a raw string, never
    a pre-built `Path`, so the original round-6 protection this validator
    exists for still fully applies there. This test exists so a future
    change that appears to "fix" this (and quietly breaks something else
    trying to) gets caught, not because the behavior is desired."""
    assert Settings(root=Path("")).root == Path(".")


# -- regression tests for round-26 audit findings -------------------------


def test_misspelled_wiki_env_var_is_flagged_not_silently_ignored(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression test for a confirmed major round-26 audit finding:
    `Settings` never set `extra="forbid"`, and pydantic-settings' default
    for an environment-sourced variable it doesn't recognize is to
    silently ignore it -- so a plausible typo like `WIKI_ROOT_DIR` (instead
    of `WIKI_ROOT`) used to be accepted with zero warning, `root` silently
    fell back to its hardcoded default, and the app started up healthy
    against the wrong directory. None of this class's other validators can
    catch this: they only ever see a value pydantic already decided
    belongs to a known field, never the fact that a variable NAME went
    unrecognized.

    Asserts a logged WARNING, not a raised `ValidationError` -- round 26's
    original fix here raised, but round 30 downgraded this to a warning
    (see `_no_unrecognized_wiki_env_vars`'s own comment): there is no
    purely syntactic way to distinguish this exact case from a
    legitimately-named, unrelated future variable that happens to extend
    the same prefix (e.g. `WIKI_ROOT_URL`), so hard-crashing the whole
    app on a heuristic with unavoidable false positives is disproportionate
    -- a warning still gives an operator the exact same actionable signal."""
    monkeypatch.setenv("WIKI_ROOT_DIR", "/some/real/vault")
    with caplog.at_level("WARNING"):
        settings = Settings()
    assert any("WIKI_ROOT_DIR" in record.message for record in caplog.records)
    # The typo'd value must still not be silently adopted as `root`.
    assert settings.root != Path("/some/real/vault")


def test_wrong_cased_wiki_env_var_name_is_still_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression guard for the fix above: pydantic-settings' own env
    source matches variable names to fields case-INsensitively by default
    (`case_sensitive` is left at its default, False) -- this check must
    match that exact behavior, not introduce a new, stricter case
    requirement of its own."""
    monkeypatch.setenv("wiki_root", "/some/real/vault")
    assert Settings().root == Path("/some/real/vault")


def test_unrelated_non_wiki_prefixed_env_vars_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression guard for the fix above: this check must only ever look
    at `WIKI_`-prefixed keys -- an ordinary, unrelated environment variable
    (PATH, HOME, some other app's own env var, etc.) must never trip it."""
    monkeypatch.setenv("SOME_OTHER_APPS_VAR", "irrelevant")
    Settings()  # must not raise


def test_correctly_spelled_wiki_env_vars_are_still_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression guard for the fix above: legitimate, correctly-spelled
    WIKI_* env vars for both real fields must continue to work exactly as
    before -- only genuinely UNRECOGNIZED names should ever be rejected."""
    monkeypatch.setenv("WIKI_ROOT", "/some/real/vault")
    monkeypatch.setenv("WIKI_HISTORY_DIRNAME", ".history")
    s = Settings()
    assert s.root == Path("/some/real/vault")
    assert s.history_dirname == ".history"


# -- regression tests for round-27 audit findings -------------------------


def test_unrelated_wiki_prefixed_env_var_does_not_crash_explicit_kwarg_construction(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Regression test for a confirmed major round-27 audit finding: the
    round-26 validator scanned the raw `os.environ` unconditionally,
    regardless of what the caller actually passed to `__init__`, and
    rejected the whole construction over an UNRELATED `WIKI_`-prefixed
    variable that merely happened to exist in the process environment -- a
    false failure with nothing to do with what was being constructed.

    What keeps this green is NOT the explicit-kwargs skip branch -- found
    auditing this in round 47, the round-27 docstring claimed it was. Two
    of `Settings`' seven fields does not clear that gate (see
    test_explicit_kwargs_skip_actually_fires_even_for_a_near_typo_env_var
    for the call that does, and config.py's comment for why the gate is
    all-or-nothing). This construction survives the scan itself: the
    variable resembles no field name, and since round 30 even a variable
    that did would only log a warning."""
    monkeypatch.setenv("WIKI_SOME_UNRELATED_TOOLS_OWN_TOKEN", "abc123")
    s = Settings(root=tmp_path / "wiki", history_dirname=".srcs")
    assert s.root == tmp_path / "wiki"


def test_wildly_unrelated_wiki_prefixed_env_var_does_not_crash_bare_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for a confirmed major round-27 audit finding: even
    on the real env-sourced path (bare `Settings()`, what `get_settings()`
    -- called eagerly at import time by main.py -- actually uses), the
    round-26 validator couldn't distinguish "a typo of one of this app's
    own fields" from "a completely unrelated variable that happens to
    share the WIKI_ prefix" (a secret-manager-injected token, another
    internal tool's config, CI/container metadata -- all realistic in a
    real deployment) -- ANY such variable crashed the ENTIRE process, not
    a scoped, ignorable error. A variable with nothing plausibly similar
    to a real field's env-var name must be left alone."""
    monkeypatch.setenv("WIKI_SOME_UNRELATED_TOOLS_OWN_TOKEN", "abc123")
    Settings()  # must not raise


def test_near_typo_of_a_real_field_is_still_flagged_on_the_env_sourced_path(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression guard for the fix above: the fuzzy-match narrowing must
    not swing so far the other way that it stops flagging genuine,
    plausible typos on the real env-sourced path -- the whole reason this
    validator exists in the first place (round 26). Asserts a logged
    WARNING, not a raised ValidationError -- see round 30's downgrade,
    documented on test_misspelled_wiki_env_var_is_flagged_not_silently_ignored
    above."""
    monkeypatch.setenv("WIKI_ROOT_DIR", "/some/real/vault")
    with caplog.at_level("WARNING"):
        Settings()
    assert any("WIKI_ROOT_DIR" in record.message for record in caplog.records)


# -- regression tests for round-28 audit findings -------------------------


def test_tilde_root_with_no_home_and_no_passwd_entry_raises_clean_validation_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for a confirmed major round-28 audit finding:
    _expand_root_tilde() called Path.expanduser() with no try/except.
    Path.expanduser() calls os.path.expanduser() internally, which falls
    back to pwd.getpwuid(os.getuid()).pw_dir when HOME is unset --
    posixpath.expanduser() itself catches a KeyError from that call (no
    matching /etc/passwd entry -- the well-known "arbitrary non-root UID"
    container pattern: OpenShift restricted SCCs, or any minimal/scratch-
    based image running as a numeric UID) and returns the path unchanged,
    but pathlib.Path.expanduser() then raises a bare RuntimeError("Could
    not determine home directory.") instead. pydantic v2 only converts
    ValueError/TypeError/AssertionError raised inside a validator into its
    own clean ValidationError -- every other exception type (including
    RuntimeError) used to propagate unmodified, crashing main.py's eager
    get_settings() import-time call with an unhelpful, context-free
    message that never even mentions WIKI_ROOT."""
    monkeypatch.delenv("HOME", raising=False)

    def raise_key_error(uid):
        raise KeyError("getpwuid(): uid not found")

    monkeypatch.setattr("pwd.getpwuid", raise_key_error)

    with pytest.raises(ValidationError, match="root"):
        Settings(root="~/wiki_data")


def test_tilde_root_still_expands_normally_when_home_is_set(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Regression guard for the fix above: the ordinary, common case (HOME
    set, a real passwd entry) must be completely unaffected -- this isn't
    a blanket "swallow all expanduser failures" change, only a clean-error
    conversion for the one genuine failure mode."""
    monkeypatch.setenv("HOME", str(tmp_path))
    settings = Settings(root="~/wiki_data")
    assert settings.root == tmp_path / "wiki_data"


# -- regression tests for round-31 audit findings -------------------------


def test_tilde_root_with_nonexistent_named_user_blames_the_username_not_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for a confirmed round-31 audit finding:
    `~someuser/...` (a NAMED user, not bare `~/...`) fails via a
    completely different lookup -- `pwd.getpwnam("someuser")`, independent
    of whether HOME is set or whether the *current* UID has a passwd entry
    -- but the round-28 fix's error message unconditionally blamed "HOME
    is unset and the current user has no matching /etc/passwd entry,"
    which is simply false here: HOME is set below, and the current user's
    own passwd lookup is never even reached for this code path. The fixed
    message must name the actual missing username instead."""
    monkeypatch.setenv("HOME", "/home/whoever-is-running-this")

    def raise_key_error(name):
        raise KeyError(f"getpwnam(): name not found: {name!r}")

    monkeypatch.setattr("pwd.getpwnam", raise_key_error)

    with pytest.raises(ValidationError) as exc_info:
        Settings(root="~someuser/wiki_data")

    message = str(exc_info.value)
    assert "someuser" in message
    assert "HOME is unset" not in message
    assert "current user has no matching" not in message


def test_tilde_root_named_user_still_expands_normally_when_the_user_exists(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Regression guard for the fix above: a `~someuser/...` value whose
    user genuinely exists must still expand normally -- this isn't a
    blanket behavior change, only a clean, accurately-attributed error for
    the one genuine failure mode."""

    class _FakePwEntry:
        pw_dir = str(tmp_path)

    monkeypatch.setattr("pwd.getpwnam", lambda name: _FakePwEntry())

    settings = Settings(root="~someuser/wiki_data")
    assert settings.root == tmp_path / "wiki_data"


# -- regression tests for round-29 audit findings -------------------------


def test_explicit_kwargs_skip_actually_fires_even_for_a_near_typo_env_var(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Regression test for a confirmed major round-29 audit finding: the
    round-27/28 "skip the env-var scan when the caller already supplied
    every field explicitly" branch compared `known` (env-PREFIXED names
    like "WIKI_ROOT") against `_explicit_init_fields` (bare field names
    like "root") -- since the prefix is always non-empty, `known <=
    {bare names}` can never be True, so this branch was dead code that
    never actually fired. This went unnoticed by round 27/28's own tests
    because they only used a WILDLY unrelated env var name (e.g.
    "WIKI_SOME_UNRELATED_TOOLS_OWN_TOKEN"), which the *separate*
    fuzzy-match filter also happens to ignore regardless of whether the
    skip branch fires -- masking the dead-code bug entirely. This test
    uses a NEAR-TYPO env var instead (one the fuzzy-match WOULD flag if
    the skip branch didn't engage first), which actually distinguishes
    the two code paths.

    Asserts NO warning was logged, not just that construction succeeded --
    round 30 downgraded the fuzzy-match's own failure mode from a raised
    ValidationError to a logged warning (see
    test_misspelled_wiki_env_var_is_flagged_not_silently_ignored), which
    means construction no longer fails either way -- a bare "did it
    raise" assertion would no longer actually distinguish "skip branch
    fired" from "skip branch is dead code again", silently losing this
    test's whole diagnostic point.

    EVERY field `Settings` declares has to be passed here. The skip branch
    fires only when the caller covered all of them, so adding a new setting
    without adding it to this call turns the test red -- which is correct,
    not noise: it's the same signal, arriving as "this construction is no
    longer fully explicit" rather than as a silent loss of coverage."""
    monkeypatch.setenv("WIKI_ROOT_DIR", "/some/other/path")  # a near-typo of WIKI_ROOT
    with caplog.at_level("WARNING"):
        s = Settings(
            root=tmp_path / "wiki",
            history_dirname=".srcs",
            versioning="auto",
            default_author="anonymous",
            mcp_token="",
            mcp_allowed_hosts="",
            require_write_preconditions=True,
            reconcile_on_startup=False,
            snapshot_stale_after_hours=24,
            allow_upload=True,
            max_upload_bytes=25_000_000,
            log_level="INFO",
        )
    assert s.root == tmp_path / "wiki"
    assert caplog.records == [], "skip branch should have prevented any warning for a fully-explicit construction"


# -- regression tests for round-30 audit findings -------------------------


def test_legitimately_named_prefix_extension_env_var_does_not_crash_the_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test for a confirmed major round-30 audit finding: the
    fuzzy typo-detector (difflib.get_close_matches, cutoff=0.6) flags any
    WIKI_-prefixed variable close enough in spelling to a known field --
    but there is no purely syntactic way to distinguish an operator's
    typo of WIKI_ROOT (e.g. WIKI_ROOT_DIR, this validator's own round-26
    motivating example) from a legitimately-named, deliberately distinct
    FUTURE setting that simply extends the same prefix (e.g.
    WIKI_ROOT_URL for a real, unrelated config knob, or an unrelated
    variable injected by a secret-manager/sidecar) -- both are
    structurally identical ("WIKI_ROOT" + a suffix). Since main.py calls
    get_settings() eagerly at import time, this used to be a hard crash
    for a variable that was never a misconfiguration at all. Downgraded
    (round 30) from a raised ValidationError to a logged warning -- the
    app must start up successfully regardless, even if it also logs a
    (in this specific case, false-positive) warning about it."""
    monkeypatch.setenv("WIKI_ROOT_URL", "https://wiki.internal.example.com")
    s = Settings()  # must not raise
    assert s.root == Path("wiki_data")  # the real field is completely unaffected


# -- regression tests for round-32 audit findings -------------------------


def test_history_dirname_with_embedded_control_character_is_rejected() -> None:
    """Regression test for a confirmed CRITICAL round-32 audit finding:
    _history_dirname_must_be_a_single_hidden_segment() only checked
    startswith('.'), absence of '/', and non-'.'/'..' after a `.strip()`
    that only trims leading/trailing whitespace -- an embedded control
    character (e.g. '.sr\ncs') survived every one of those checks
    unmodified. This silently defeats SimpleRCS's own path-vs-content
    detection heuristic (any string containing '\n' is treated as
    literal RCS content to parse, not a file path to open/create),
    causing PERMANENT, SILENT, WIKI-WIDE loss of all page history from
    process start, completely broken If-Match/If-None-Match optimistic
    concurrency, and the server's absolute filesystem path plus raw
    internal RCS block text leaking into every ETag/version field."""
    with pytest.raises(ValidationError, match="history_dirname"):
        Settings(history_dirname=".sr\ncs")


def test_root_with_embedded_control_character_is_rejected() -> None:
    """Regression test for the same round-32 finding applied to `root`:
    _root_must_not_be_empty()'s `mode="before"` validator checked only
    for emptiness/whitespace, never for embedded control characters,
    which cause the identical SimpleRCS path-vs-content misdetection."""
    with pytest.raises(ValidationError, match="root"):
        Settings(root="/var/data/wiki\ndata")


def test_history_dirname_and_root_without_control_characters_are_unaffected(
    tmp_path: Path,
) -> None:
    """Regression guard for the fixes above: ordinary values (no control
    characters) must be completely unaffected."""
    s = Settings(root=tmp_path / "wiki", history_dirname=".srcs")
    assert s.history_dirname == ".srcs"
    assert s.root == tmp_path / "wiki"


# -- regression tests for round-33 audit findings -------------------------


@pytest.mark.parametrize("bad_root", ["version_notes", "ver-history", "@team-wiki", "#shared-notes", "versions"])
def test_relative_root_that_looks_like_rcs_content_prefix_is_rejected(bad_root: str) -> None:
    """Regression test for a confirmed CRITICAL round-33 audit finding:
    SimpleRCS's own constructor decides whether a `str` argument is a
    file path or literal RCS content to parse in-memory via `if
    os.path.exists(p) or (not p.startswith(("@", "ver", "#")) and "\\n"
    not in p)`. Round 32 already guarded the "\\n" half of this exact
    heuristic (see _has_control_character), but not this half. A
    perfectly ordinary, non-malicious RELATIVE WIKI_ROOT (this class's
    own default is itself relative) whose composed history-file path
    happens to start with "@", "ver", or "#" makes SimpleRCS silently
    treat the path string as literal content instead of creating a real
    file -- permanently discarding all page history and leaking the
    server's own path plus raw internal RCS block text into every
    ETag/version field."""
    with pytest.raises(ValidationError, match="history-file path"):
        Settings(root=bad_root)


def test_relative_root_not_matching_the_rcs_content_prefix_is_still_accepted() -> None:
    """Regression guard for the fix above: an ordinary relative root that
    doesn't happen to collide with SimpleRCS's own reserved prefixes
    must be completely unaffected."""
    assert Settings(root="my_wiki_data").root == Path("my_wiki_data")


def test_absolute_root_is_never_flagged_regardless_of_the_next_path_segment() -> None:
    """Regression guard: an absolute root always makes the composed
    history-file path start with '/', which can never collide with
    SimpleRCS's "@"/"ver"/"#" prefixes -- even if the NEXT path segment
    would otherwise be a false trigger on its own."""
    assert Settings(root="/data/version_notes").root == Path("/data/version_notes")


def test_default_root_is_not_flagged_by_the_rcs_content_prefix_check() -> None:
    """Pinning test: this class's own default root (a relative path) must
    never trip its own new validator -- a real regression here would
    break the app for every user who doesn't set WIKI_ROOT at all."""
    Settings()  # must not raise


# -- regression tests for a confirmed MEDIUM round-42 audit finding -------


@pytest.mark.parametrize(
    "bad_char",
    ["‮", "‪", "⁦", " ", " ", ""],
    ids=["RLO", "LRE", "LRI", "LINE-SEP", "PARA-SEP", "NEL"],
)
def test_root_and_history_dirname_reject_unicode_bidi_and_line_break_codepoints(bad_char: str) -> None:
    """Regression test for a confirmed MEDIUM round-42 audit finding:
    _has_control_character() (config.py) -- shared by root/history_dirname's
    own validators here, dependencies.get_author(), and (through
    storage/local.py's round-42 fix) every page path -- used to only check
    `ord(ch) < 0x20 or ord(ch) == 0x7F`, the ASCII C0/DEL range. Unicode
    NEL (U+0085, a C1 control character that fails BOTH halves of that
    check), LINE SEPARATOR (U+2028), PARAGRAPH SEPARATOR (U+2029), and the
    bidi-override/embedding/isolate control block (U+202A-U+202E,
    U+2066-U+2069) all sailed through unfiltered. RLO (U+202E) specifically
    is the "Trojan Source"/CVE-2021-42574 filename-spoofing primitive --
    see _BIDI_CONTROL_CODEPOINTS's own docstring for the full reasoning.
    Widened via the new shared `_is_unsafe_control_or_bidi_codepoint()`.

    `bad_char` is placed in the MIDDLE of each value, not at an edge --
    found while writing this test: three of the six codepoints (NEL/LINE
    SEPARATOR/PARAGRAPH SEPARATOR) are also classified as whitespace by
    Python's own `str.isspace()`, so a TRAILING placement would just get
    silently trimmed by `_history_dirname_must_be_a_single_hidden_segment()`'s
    own pre-existing `value.strip()` (round 14) before the control-
    character check below it ever runs -- correct, intentional behavior
    for genuinely trailing whitespace (identical to how an ordinary
    trailing space is already handled), not a gap in THIS fix. A
    mid-string placement (matching the original round-32 test's own
    `".sr\\ncs"` shape) is what actually exercises the check this test is
    for."""
    with pytest.raises(ValidationError, match="history_dirname"):
        Settings(history_dirname=".sr" + bad_char + "cs")
    with pytest.raises(ValidationError, match="root"):
        Settings(root="/var/data/wiki" + bad_char + "data")


def test_root_and_history_dirname_still_allow_ordinary_unicode_text() -> None:
    """Regression guard for the fix above: ordinary, non-control Unicode
    text (Korean, this deployment's own real-world content per the
    futureworklab.co.kr domain -- see multiple other docstrings in this
    codebase on why that's not a hypothetical concern here) must be
    completely unaffected by the widened bidi/line-break check."""
    s = Settings(root="/data/위키", history_dirname=".소스")
    assert s.root == Path("/data/위키")
    assert s.history_dirname == ".소스"


# -- .env file support ----------------------------------------------------
#
# `Settings(_env_file=...)` throughout, not a `.env` in the working
# directory: `model_config["env_file"]` is resolved once, when the class is
# defined, and tests/conftest.py deliberately disables it before this module
# is ever imported (see the comment there -- the suite must not read a
# developer's real `.env`). Per-instance is the same pydantic-settings
# machinery with the source named explicitly. That the DEFAULT is `.env` is
# covered separately, in a subprocess, at the bottom.


def test_settings_are_read_from_a_dotenv_file(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("WIKI_MCP_TOKEN=from-dotenv\n", encoding="utf-8")

    assert Settings(_env_file=env).mcp_token == "from-dotenv"


def test_a_real_environment_variable_wins_over_the_dotenv_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The precedence a deployment depends on: systemd's `EnvironmentFile=`
    or a container's `--env-file` must override a stale `.env` someone left
    in the working directory, not be shadowed by it."""
    env = tmp_path / ".env"
    env.write_text("WIKI_MCP_TOKEN=from-dotenv\n", encoding="utf-8")
    monkeypatch.setenv("WIKI_MCP_TOKEN", "from-real-env")

    assert Settings(_env_file=env).mcp_token == "from-real-env"


def test_a_dotenv_file_shared_with_other_tools_does_not_break_startup(tmp_path: Path) -> None:
    """Regression guard for the reason `extra="ignore"` is not optional.
    pydantic-settings defaults to `extra="forbid"`, and unlike environment
    variables (filtered by `env_prefix` before the model ever sees them)
    EVERY key in a `.env` is parsed and offered -- so one shared `.env`, the
    shape most of them actually have, crashed this app at import on a
    variable that has nothing to do with it."""
    env = tmp_path / ".env"
    env.write_text(
        "DATABASE_URL=postgres://localhost/other\nSOME_OTHER_TOOL_KEY=xyz\nWIKI_MCP_TOKEN=mine\n",
        encoding="utf-8",
    )

    assert Settings(_env_file=env).mcp_token == "mine"


def test_a_typo_in_the_dotenv_file_is_flagged_the_same_as_one_in_the_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Adding `.env` support must not create a blind spot: `.env` is the
    MORE likely place for a typo (nothing echoes it back, and a shell at
    least tab-completes), so the warning has to reach there too.

    `monkeypatch.chdir` because the typo scan reads whatever
    `model_config["env_file"]` names -- the class-level default -- which is
    what a real deployment has; `_env_file` only redirects where VALUES come
    from."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(Settings.model_config, "env_file", ".env")
    (tmp_path / ".env").write_text("WIKI_MCP_TOEKN=oops\n", encoding="utf-8")

    with caplog.at_level("WARNING"):
        Settings()

    assert "WIKI_MCP_TOEKN" in caplog.text


def test_an_unrelated_dotenv_key_is_not_flagged_as_a_typo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The same fuzzy-match discipline the environment scan already uses --
    a genuinely unrelated variable must stay quiet, or the warning becomes
    noise everyone learns to ignore."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(Settings.model_config, "env_file", ".env")
    (tmp_path / ".env").write_text("DATABASE_URL=x\nSOME_OTHER_TOOL_KEY=y\n", encoding="utf-8")

    with caplog.at_level("WARNING"):
        Settings()

    assert caplog.records == []


def test_wiki_env_file_itself_is_never_reported_as_a_typo(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`WIKI_ENV_FILE` is a real, documented variable this app reads -- it
    just isn't a FIELD, and the fuzzy match only knows about fields. Without
    an explicit exclusion the app warns that its own supported configuration
    looks like a typo."""
    monkeypatch.setenv("WIKI_ENV_FILE", "")

    with caplog.at_level("WARNING"):
        Settings()

    assert caplog.records == []


def test_a_missing_or_unreadable_dotenv_file_is_not_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No `.env` at all is the normal case, and it must stay silent -- the
    typo scan is best-effort by construction (see `_dotenv_keys`): an app
    that boots correctly must not then die trying to warn about one."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setitem(Settings.model_config, "env_file", ".env")
    assert Settings().mcp_token == ""

    (tmp_path / ".env").mkdir()  # a DIRECTORY where a file is expected
    assert Settings().mcp_token == ""


def test_the_default_env_file_is_dotenv_and_wiki_env_file_overrides_it(tmp_path: Path) -> None:
    """The DEFAULT wiring, which no in-process test can see: `env_file` is
    resolved once at class definition, and this suite disables it before
    importing anything (tests/conftest.py). A subprocess is the only place
    the real default exists.

    Also covers the escape hatch that makes that possible -- `WIKI_ENV_FILE`
    naming a different path, and `""` meaning none -- since all three
    behaviours come from the same one-line resolution."""
    (tmp_path / ".env").write_text("WIKI_MCP_TOKEN=default-path\n", encoding="utf-8")
    (tmp_path / "other.env").write_text("WIKI_MCP_TOKEN=named-path\n", encoding="utf-8")
    program = "from wiki_api.config import Settings; print(Settings().mcp_token)"
    repo_root = Path(__file__).resolve().parent.parent

    def run(env_file: str | None) -> str:
        env = {**os.environ, "PYTHONPATH": str(repo_root)}
        env.pop("WIKI_MCP_TOKEN", None)
        if env_file is None:
            env.pop("WIKI_ENV_FILE", None)
        else:
            env["WIKI_ENV_FILE"] = env_file
        result = subprocess.run(  # noqa: S603
            [sys.executable, "-c", program],
            capture_output=True,
            text=True,
            cwd=tmp_path,
            env=env,
            timeout=60,
            check=True,
        )
        return result.stdout.strip()

    assert run(None) == "default-path", "unset WIKI_ENV_FILE must fall back to ./.env"
    assert run("other.env") == "named-path", "WIKI_ENV_FILE must redirect to the named file"
    assert run("") == "", "empty WIKI_ENV_FILE must read no file at all"


def test_the_example_file_only_names_real_settings() -> None:
    """`.env.example` is the tracked template people copy. Every `WIKI_*` it
    mentions has to be a field that exists, or it teaches the typo this
    module's own validator exists to catch."""
    example = (Path(__file__).resolve().parent.parent / ".env.example").read_text(encoding="utf-8")
    # Only ASSIGNMENTS, commented-out or not -- `^#?WIKI_NAME=`. An earlier
    # version of this split every line containing "WIKI_" on "=", which read
    # a sentence beginning "WIKI_ENV_FILE names which file this is" as a
    # variable called exactly that. Prose about a setting is not a
    # declaration of one.
    named = set(re.findall(r"(?m)^\s*#?\s*(WIKI_[A-Z0-9_]+)\s*=", example))
    # `WIKI_ENV_FILE` is deliberately in the allowed set without being a
    # field: it decides where fields are READ FROM, so it cannot be one
    # (it would be self-referential), but it is real, documented, and worth
    # naming in the template -- if only to say that setting it there does
    # nothing.
    known = {f"WIKI_{name}".upper() for name in Settings.model_fields} | {"WIKI_ENV_FILE"}

    assert {n for n in named if n.startswith("WIKI_")} <= known


@pytest.mark.parametrize("hours", [-1, -24, -999])
def test_a_negative_staleness_threshold_is_rejected_not_silently_off(hours: int, tmp_path: Path) -> None:
    """`0` means off, and a negative meant off too -- silently. The reader
    compares an age against the threshold, and nothing is ever older than a
    negative one, so the banner simply never fires again.

    That banner is the only mechanism that tells a human the vault backup has
    stopped (SPEC 9.6), and 9.6 exists because the identical shape had already
    happened once: a non-numeric `VERIFY_EVERY_DAYS` wedged the weekly restore
    proof permanently while every run kept reporting success."""
    root = tmp_path / "wiki"
    root.mkdir()

    with pytest.raises(ValidationError, match="0 or greater"):
        Settings(root=root, snapshot_stale_after_hours=hours)


def test_zero_staleness_threshold_is_still_accepted_as_off(tmp_path: Path) -> None:
    root = tmp_path / "wiki"
    root.mkdir()

    assert Settings(root=root, snapshot_stale_after_hours=0).snapshot_stale_after_hours == 0


@pytest.mark.parametrize("token", ["   ", "\t", "\n", " \t "])
def test_a_whitespace_only_mcp_token_is_rejected(token: str, tmp_path: Path) -> None:
    """Empty is the documented "do not mount" state. Whitespace-only is
    truthy, so it MOUNTS the write surface with a space as the secret --
    which nobody chooses, and which fails in the worst direction: the endpoint
    appears and the operator believes their intended token is guarding it."""
    root = tmp_path / "wiki"
    root.mkdir()

    with pytest.raises(ValidationError, match="whitespace only"):
        Settings(root=root, mcp_token=token)


def test_an_unset_mcp_token_still_means_the_surface_is_not_mounted(tmp_path: Path) -> None:
    root = tmp_path / "wiki"
    root.mkdir()

    assert Settings(root=root, mcp_token="").mcp_token == ""


# -- round 52 -------------------------------------------------------------


@pytest.mark.parametrize(
    "codepoint",
    [0x80, 0x84, 0x8F, 0x9B, 0x9D, 0x9F],
    ids=["PAD", "IND", "SS3", "CSI", "OSC", "APC"],
)
def test_the_eight_bit_spelling_of_a_control_function_is_refused_like_the_seven_bit_one(codepoint: int) -> None:
    """Regression test for a confirmed round-52 audit finding: the guard
    blocked the 7-bit ESC form of an ANSI sequence and admitted the 8-bit C1
    form of the SAME control function.

    `_is_unsafe_control_or_bidi_codepoint()` covered C0, DEL, three Unicode
    line breaks, nine bidi controls -- and exactly ONE member of the C1 range
    U+0080-U+009F, NEL (U+0085), included on `str.splitlines()` grounds
    rather than as a control code. The other 31 include U+009B (CSI, the
    8-bit equivalent of `ESC [`), U+009D (OSC, `ESC ]`) and U+008F (SS3), so
    `dependencies.get_author()`'s stated threat -- "ESC (0x1B), the trigger
    for ANSI/terminal escape sequences" -- was refused in one spelling and
    admitted in the other, by the same predicate, for author names,
    `root`/`history_dirname` and page paths alike. Measured before the fix:
    `PUT /pages/%1B31mred.md` -> 400 "path must not contain control
    characters", `PUT /pages/%C2%9B31mred.md` -> 201 Created, leaving a file
    literally named `\\x9b31mred.md` in the vault and its name committed to
    `.srcs`, where history is never deleted.

    The whole range is refused, not the three named codepoints, because a
    written-out list of the interesting members is the rot this codebase
    names repeatedly; U+0080-U+009F carries no assigned character in Unicode
    at all, so refusing all of it costs nothing. The ids above are a sample
    of the range, including both its ends."""
    from wiki_api.config import _has_control_character

    bad_char = chr(codepoint)
    assert _has_control_character(bad_char), f"U+{codepoint:04X} is a C1 control character"

    with pytest.raises(ValidationError, match="history_dirname"):
        Settings(history_dirname=".sr" + bad_char + "cs")
    with pytest.raises(ValidationError, match="root"):
        Settings(root="/var/data/wiki" + bad_char + "data")


def test_the_printable_latin1_letters_next_to_the_c1_range_are_still_accepted() -> None:
    """Regression guard for the fix above, and the reason it is not
    over-broad. The characters a European name really uses live at U+00A0
    and above -- `ü` is U+00FC, `é` is U+00E9 -- so widening the refusal to
    U+0080-U+009F must not touch them. Measured against the vault this repo
    serves: 113 pages, zero filenames and zero bytes of page content
    anywhere in U+0080-U+009F."""
    from wiki_api.config import _has_control_character

    assert not _has_control_character("Müller")
    assert not _has_control_character("café")
    assert not _has_control_character(chr(0xA0)), "U+00A0 is the first codepoint above the range"
    settings = Settings(root="/data/café", history_dirname=".sürce")
    assert settings.root == Path("/data/café")


def test_a_page_path_carrying_an_eight_bit_control_is_refused_over_http(client) -> None:
    """The half of the round-52 C1 finding that is durable on disk: the page
    path becomes a real filename in the vault, and `.srcs` history is never
    deleted, so a name created once cannot be taken back. Both spellings of
    the same control function must get the same answer -- 400, and no file.

    Fails rather than hangs without the fix: the 8-bit row returned 201."""
    for path in ("%1B31mred.md", "%C2%9B31mred.md"):
        response = client.put(f"/pages/{path}", json={"content": "x\n"})
        assert response.status_code == 400, path
        assert "control characters" in response.json()["detail"]


# -- round 56 -------------------------------------------------------------


@pytest.mark.parametrize("level", ["INFOO", "info!", "verbose", "NOTSET", "20", ""])
def test_an_unknown_log_level_is_rejected_rather_than_silently_swallowing_every_record(
    level: str, tmp_path: Path
) -> None:
    """`logging` will not catch this for us, which is the whole reason the
    validator enumerates the accepted names. `logging.getLevelName("INFOO")`
    does not raise -- it returns the string "Level INFOO" -- and
    `basicConfig(level="INFOO")` accepts it, giving the root logger a level no
    record can ever match. Every log line in the process then disappears while
    the process starts up looking perfectly healthy, and the thing that
    disappears with them is the only mitigation SPEC 4.5's fifth residual has.

    `NOTSET` is refused too, deliberately: as a `basicConfig` level it means
    "log everything", i.e. DEBUG, under a name an operator reads as "off"."""
    root = tmp_path / "wiki"
    root.mkdir()

    with pytest.raises(ValidationError, match="CRITICAL/ERROR/WARNING/INFO/DEBUG"):
        Settings(root=root, log_level=level)


@pytest.mark.parametrize("level", [" info ", "info", "Info", "\tDEBUG\n"])
def test_a_log_level_is_normalized_the_way_the_env_file_hands_it_over(level: str, tmp_path: Path) -> None:
    """This arrives from `.env` or a container's env block, where trailing
    whitespace and lowercase are ordinary. Normalizing rather than rejecting
    keeps the validator aimed at values that are genuinely not levels."""
    root = tmp_path / "wiki"
    root.mkdir()

    assert Settings(root=root, log_level=level).log_level == level.strip().upper()


def test_the_default_log_level_keeps_the_capture_line_that_is_the_only_mitigation(tmp_path: Path) -> None:
    """SPEC 4.5's fifth residual cannot be blocked or warned about, so the one
    thing left is the INFO line a successful capture emits. Anything above
    INFO here switches that off -- so the default is a decision, not an
    inherited convention, and it is pinned."""
    root = tmp_path / "wiki"
    root.mkdir()

    assert Settings(root=root).log_level == "INFO"


@pytest.mark.parametrize("value", ["", "   ", "two\nlines", "x" * 201])
def test_an_unusable_default_author_is_refused_at_startup(value: str) -> None:
    with pytest.raises(ValidationError, match="WIKI_DEFAULT_AUTHOR"):
        Settings(default_author=value)
