"""Minimal HTML page shell + fragment builders for the wiki UI.

Plain f-strings, not a template engine: this is a handful of small screens
(see docs/SPEC.md §5.3), and pulling in Jinja2 (or similar) for that is
more new-dependency-and-machinery than the job needs — consistent with the
"lightweight" principle driving the rest of this POC. All user-controlled
text passed into these functions must already be HTML-escaped by the caller
(or come from a trusted renderer like wiki_api.render, which escapes as
part of markdown rendering) — these functions do no escaping of their own
except where noted.

Design: references FutureworkLabCorp's AxFlow SDK docs site
(docs.axflow.io) per the original kickoff Slack thread, which asked for
this project's style to follow it — superseding the earlier "delta/
archival" ledger palette (amber/brass, serif headings) from commit
6fe9188, which is retired. Every token below traces back to something
actually found on that site (fetched and inspected directly), not a
guess at "what AxFlow-ish might look like":
  - Font stack is a verbatim copy of AxFlow's own `html { font-family:
    ... }` declaration (Pretendard, Inter, -apple-system, ...). Pretendard
    itself is NOT loaded as a webfont here, though — no `@font-face`, no
    CDN `<link>` — it's listed only as the first preference, so it's used
    if a viewer already has it installed and every other viewer falls
    through to Inter/system-ui with zero network cost. That keeps the
    "no external dependency for something this small" discipline the rest
    of this file follows (the one deliberate, pinned-and-documented
    exception being KaTeX below) while still faithfully matching AxFlow's
    declared stack.
  - `--accent` is AxFlow's own brand hue/saturation
    (`--nextra-primary-hue: 220deg`, `--nextra-primary-saturation: 88%`,
    read out of their compiled CSS) converted to concrete hex at a chosen
    lightness per color-scheme (46% light / 62% dark, for contrast against
    this file's own background tones -- AxFlow doesn't expose a single
    fixed lightness itself).
  - Dark-mode `--bg` is AxFlow's exact `--nextra-bg-primary: #0a0a0a`.
  - `--add`/`--del` (diff view) come from AxFlow's Shiki syntax-highlighter
    token palette (their code blocks' ANSI green/red), not an arbitrary
    choice -- there's no diff view on their site to copy directly, so this
    is the closest real AxFlow-sourced color for that role.
No serif anywhere now (AxFlow's docs are sans throughout); headings lean
on weight instead of a second typeface for hierarchy. Monospace keeps
version/metadata/code visually distinct, same as before, just reordered
to put JetBrains Mono first to match AxFlow's own code-font stack.
"""

import json
from html import escape

_SANS = 'Pretendard, Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif'
_MONO = '"JetBrains Mono", ui-monospace, "SF Mono", "Cascadia Code", Consolas, monospace'

_CSS = f"""
:root {{
  color-scheme: light dark;
  --bg: #FFFFFF; --bg-raised: #F5F5F5; --ink: #171717; --ink-dim: #6B7280;
  --rule: #E5E7EB; --accent: #0E53DD; --accent-ink: #FFFFFF;
  /* --accent-solid: the *same* blue in both themes (not re-lightened for
  dark mode the way --accent itself is) -- reserved for a solid fill with
  fixed-white text on top (buttons, the HEAD badge, the skip-link, the
  wordmark's ".srcs" pill). --accent's own dark-mode value (#4982F3,
  lightened for legibility as *foreground* text/icon color against this
  file's dark background tones) only gives 3.64:1 contrast against white
  when reused as a background plate -- fails WCAG AA's 4.5:1 for normal
  text (found auditing this: the light-mode pairing passes at 6.36:1, so
  this only ever showed up in dark mode). #0E53DD keeps 6.36:1 against
  white regardless of theme, and reads as "accent blue" against a dark
  page background just fine for a filled UI element (unlike inline link
  text sitting directly on that background, which does need the lighter
  dark-mode --accent for its own legibility -- that usage is untouched). */
  --accent-solid: #0E53DD;
  --add: #28A745; --del: #D73A49; --add-bg: rgba(40,167,69,0.12); --del-bg: rgba(215,58,73,0.12);
  /* --warn: the callout warning/question icon+border color used to be a
  bare hardcoded #c99a3a with no dark-mode override at all (so the same
  washed-out value got reused, unadjusted, against a near-black
  background too). In light mode it measured 2.57:1 against white --
  below WCAG's 3:1 minimum for non-text UI content (an icon glyph/border,
  not body text) -- found auditing this in round 11. #9A6700/#E3B341 are
  GitHub Primer's own light/dark "attention" tokens (a real design
  system's already-vetted amber pair, same "borrow a real source instead
  of guessing" approach as --add/--del above).
  Contrast ratios: --warn is only ever used inside .callout (see below),
  which sets `background: var(--bg-raised)`, not `--bg` -- so the number
  that actually matters is against --bg-raised (#F5F5F5 light /
  #171717 dark), not the plain page background. Recomputed against the
  real backdrop (round 11's version of this comment checked against
  --bg/white instead, understating -- not overstating -- the risk):
  4.46:1 light, 9.21:1 dark. Both still comfortably clear the applicable
  3:1 non-text-UI threshold; light mode does NOT also clear the stricter
  4.5:1 body-text threshold the way round 11's comment claimed (found
  auditing this in round 12) -- immaterial here since --warn is only ever
  used for an icon glyph and a border, never for body text, but worth
  getting right since a future reuse of this token for actual text
  wouldn't be safe in light mode without its own check. */
  --warn: #9A6700;
  /* --diff-add-text/--diff-del-text: .diff-add/.diff-del render *actual
  diff-line text* (not decoration -- see routers/views.py's
  _render_diff_lines, which keeps the unified diff's own leading +/-
  character in the escaped text, so the color is a redundant cue on top
  of dual-coded text, not the only signal) directly on --add-bg/--del-bg,
  a translucent tint of --add/--del composited over the *actual rendering
  backdrop* -- and that backdrop is --bg-raised, not --bg: .diff-add/
  .diff-del render inside `<pre class="diff-view">` (routers/views.py),
  and this file's own global `pre {{ background: var(--bg-raised); }}` rule
  (see below) is what --add-bg/--del-bg actually composite over. Reusing
  --add/--del as the text color there measured only 2.76:1 (add) / 3.86:1
  (del) against that composited tint in light mode -- both well under
  WCAG AA's 4.5:1 for normal text (found auditing this in round 11
  against --bg; recomputed in round 12 against the real --bg-raised
  backdrop, the ratios move slightly but the same conclusion holds --
  still failing). These are darkened along the same hue specifically for
  that pairing.

  --diff-add-text is ALSO reused (round 16) for .callout-tip/
  .callout-success's icon+border, which sit on that same --bg-raised
  backdrop (.callout itself is `background: var(--bg-raised)`, see
  below) -- NOT "the plain page background", which an earlier version of
  this comment incorrectly claimed for every callout icon/border use of
  --add/--del. That claim happens to still be harmless for --del's own
  callout use (.callout-danger/.callout-failure/.callout-bug): --del
  measures 4.20:1 against --bg-raised, clearing the 3:1 non-text floor
  anyway, coincidentally (red starts darker than green at the same
  nominal brightness) -- but --add's identical callout use measured only
  2.87:1, genuinely failing, which is why only --add (not --del) needed
  reassigning to a darkened token here. --del itself is left untouched. */
  --diff-add-text: #196E2B; --diff-del-text: #B8202F;
  /* --diff-hunk-text: .diff-hunk (the "@@ -N,M +N,M @@" hunk-header
  line(s) in a diff) renders var(--ink-dim) directly -- the SAME
  composited-background bug the --diff-add-text/--diff-del-text comment
  just above documents fixing for .diff-add/.diff-del, just never applied
  here too. .diff-hunk sits on the identical --bg-raised backdrop (same
  <pre class="diff-view">), and --ink-dim (#6B7280) vs --bg-raised
  (#F5F5F5) measures 4.434:1 -- just under WCAG AA's 4.5:1 floor for
  normal text (found auditing this in round 14; dark mode already passes
  at 7.06:1, so this is light-mode-only, same as the sibling fix). Kept
  the same neutral-gray hue as --ink-dim, just darkened enough to clear
  the threshold with real margin (5.49:1), not shaved to the bare minimum. */
  --diff-hunk-text: #5B6472;
  /* --control-border: `--rule` (#E5E7EB light / #27272A dark) is used
  throughout this file for decorative/structural dividers (table cell
  borders, the sidebar/TOC left rule, the graph-canvas container edge,
  etc.), where a barely-visible hairline is the intended, deliberately
  subtle look. Form CONTROLS -- textarea.wiki-editor, .wiki-toolbar/
  .diff-form/.graph-toolbar's plain (non-solid-accent) input/button
  elements -- are a different WCAG category: SC 1.4.11 (non-text
  contrast) requires >=3:1 against the adjacent background for the visual
  boundary of a UI COMPONENT, since that border is often the ONLY cue
  distinguishing "this is a text field" from "this is empty page"
  (several of these controls set `background: var(--bg)`, identical to
  the surrounding page). `--rule` measures only 1.14:1-1.33:1 against
  every backdrop these controls actually sit on (`--bg`/`--bg-raised`, in
  both color schemes) -- far below the 3:1 floor, and the only stronger
  cue anywhere is `:focus-visible`'s 2px outline, which by definition
  only appears once the control already has keyboard focus, doing
  nothing for a low-vision user trying to LOCATE the control first
  (found auditing this in round 27). `--control-border` reuses
  `--ink-dim` verbatim (aliased, not a new hex value -- `--ink-dim`
  already exists in this file for exactly this "muted but clearly
  legible" role, and already clears >=4.43:1 in light mode / >=7.06:1 in
  dark mode against BOTH `--bg` and `--bg-raised`, comfortably past the
  3:1 requirement in every combination these controls use) -- applied
  ONLY to the specific form-control selectors named above, not `--rule`'s
  other, genuinely-decorative use sites, which are unaffected. */
  --control-border: var(--ink-dim);
}}
@media (prefers-color-scheme: dark) {{
  :root {{
    --bg: #0A0A0A; --bg-raised: #171717; --ink: #EDEDED; --ink-dim: #9CA3AF;
    --rule: #27272A; --accent: #4982F3; --accent-ink: #FFFFFF;
    --add: #34D058; --del: #F97583; --add-bg: rgba(52,208,88,0.14); --del-bg: rgba(249,117,131,0.14);
    --warn: #E3B341;
    --control-border: var(--ink-dim);
    /* Dark mode's --add/--del-on-tint pairing already passes against the
    real --bg-raised-composited backdrop (6.85:1 add / 5.48:1 del --
    round 11's comment claimed 7.89:1/6.27:1, computed against --bg
    instead; recomputed in round 12 -- still comfortably >=4.5:1 either
    way), so the diff-text tokens are just aliased back to --add/--del
    here rather than needing their own darkened values -- no change in
    appearance from before this fix, only light mode does. Same for
    --diff-hunk-text: dark mode's --ink-dim-on-bg-raised pairing already
    passes at 7.06:1, so it's just aliased back to --ink-dim. */
    --diff-hunk-text: var(--ink-dim);
    --diff-add-text: var(--add); --diff-del-text: var(--del);
  }}
}}

* {{ box-sizing: border-box; }}
html {{ background: var(--bg); }}
body {{
  margin: 0; background: var(--bg); color: var(--ink);
  font-family: {_SANS};
  line-height: 1.65; -webkit-font-smoothing: antialiased;
}}

/* The border/background span the full viewport width (a navbar that just
stops at some column width mid-page looks broken), but its *content*
lines up with the capped-and-centered 90rem shell below it -- same split
AxFlow's own navbar uses (a full-bleed bar, `mx-auto max-w-[90rem]` on
what's inside it) -- otherwise the nav links drift out to the far corner
of an ultra-wide viewport while the sidebar/TOC they're visually paired
with sit centered 100s of px inward. */
/* Standard "skip to content" pattern: off-screen until the link itself
receives keyboard focus (Tab from the very top of the page), then snaps
into view above everything else. Lets a keyboard/screen-reader user jump
straight past the header nav + full page-tree sidebar (potentially long,
per _render_sidebar_tree's own docstring) to #main-content in one
keystroke, instead of tabbing through every nav link and sidebar entry
first (found auditing this -- there was previously no way to do this at
all). */
.skip-link {{
  position: absolute; top: -3rem; left: 0.75rem; z-index: 100;
  /* --accent-solid, not --accent -- see :root's comment on that variable;
  a fixed-white-text-on-solid-fill control needs the contrast-stable one. */
  background: var(--accent-solid); color: #fff; padding: 0.6em 1em; border-radius: 4px;
  font-family: {_SANS}; font-size: 0.9rem; font-weight: 600; text-decoration: none;
}}
.skip-link:focus {{ top: 0.75rem; }}
/* Standard "visually hidden but still in the accessibility tree" pattern
(not display:none/visibility:hidden, both of which remove it from screen
readers too) -- used for form labels that give an input a real accessible
name without changing anything sighted users see (e.g. the edit page's
textarea, whose only visible context is the page-level "Edit" heading, not
its own label -- see routers/views.py's edit_page_view). */
.sr-only {{
  position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
  overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0;
}}
.site-header {{ border-bottom: 1px solid var(--rule); }}
.site-header-inner {{
  max-width: 90rem; margin: 0 auto; padding: 0.9rem 1.5rem;
  display: flex; align-items: center; justify-content: space-between; gap: 1rem; flex-wrap: wrap;
}}
.wordmark {{
  display: inline-flex; align-items: baseline; gap: 0.55rem;
  font-family: {_SANS}; font-weight: 600; font-size: 1.1rem; color: var(--ink); text-decoration: none;
}}
.wordmark .tag {{
  font-family: {_MONO}; font-size: 0.68rem; letter-spacing: 0.04em;
  /* --accent-solid, not --accent -- see :root's comment. */
  color: var(--accent-ink); background: var(--accent-solid); padding: 0.18em 0.5em; border-radius: 3px;
}}
.site-nav {{ display: flex; gap: 1.3rem; font-size: 0.88rem; }}
.site-nav a {{ color: var(--ink-dim); text-decoration: none; }}
.site-nav a:hover {{ color: var(--accent); }}

/* Matches AxFlow's own actual shell (inspected directly, see
_CSS/page_shell's other AxFlow notes): the *whole* 3-part layout is
capped at 90rem and centered in the viewport (AxFlow: `mx-auto
max-w-[90rem]` on its outer row) rather than stretching sidebar-to-edge
and toc-to-edge -- without this, wide viewports read as "broken", not
just "not centered". Unlike AxFlow's own prose-width-capped article
(`max-w-6xl` inside a `justify-center`'d row, so short of that cap it
floats as a narrow centered column with dead space before the TOC), the
article here fills whatever width the layout actually gives it --
`.page-wrap` is `flex: 1` (grow), not shrink-to-fit, so it takes all the
space next to the fixed-width TOC rather than centering as a narrow pair.
`min-width: 0` on every content-bearing flex item still matters here: a
flex item's automatic minimum width is its content's min-content size by
default, so one long unbroken table cell/code span could otherwise force
a column wider than intended and spill into its neighbor.
Below 900px everything stacks in DOM order (sidebar, then content, then
the aside/TOC rail) instead of a hamburger/overlay toggle -- no JS
framework here to drive one, and a plain stack degrades fine (sidebar
folders are collapsed via native <details>, so it's not a wall of links,
and the aside rail landing after the article at the bottom of the page
is a reasonable place for "on this page"/backlinks on a phone anyway). */
.shell-layout {{ max-width: 90rem; margin: 0 auto; }}
.shell-layout.has-sidebar {{ display: block; }}
@media (min-width: 900px) {{
  .shell-layout.has-sidebar {{ display: flex; align-items: flex-start; }}
  .sidebar {{ flex: none; width: 230px; }}
  .content-group {{ flex: 1; min-width: 0; }}
}}
@media (min-width: 1024px) {{
  .shell-layout.has-toc .content-group {{ display: flex; align-items: flex-start; gap: 2.5rem; }}
  .shell-layout.has-toc .page-wrap {{ flex: 1; }}
  .shell-layout.has-toc .page-aside {{ flex: none; width: 230px; }}
}}
.sidebar, .content-group, .page-wrap, .page-aside {{ min-width: 0; }}
.sidebar {{
  padding: 1.5rem 1.2rem; border-bottom: 1px solid var(--rule); font-size: 0.86rem;
}}
@media (min-width: 900px) {{
  .sidebar {{
    border-bottom: none; border-right: 1px solid var(--rule);
    position: sticky; top: 0; height: 100vh; overflow-y: auto;
  }}
}}
.sidebar-section-label {{
  font-family: {_MONO}; font-size: 0.72rem; text-transform: uppercase; letter-spacing: 0.06em;
  color: var(--ink-dim); margin-bottom: 0.6rem;
}}
.sidebar-tree {{ list-style: none; margin: 0; padding-left: 0; }}
.sidebar-tree ul {{ list-style: none; margin: 0; padding-left: 0.85rem; }}
.sidebar-tree li {{ margin: 0.1rem 0; }}
.sidebar-tree a {{
  display: block; padding: 0.28em 0.45em; border-radius: 4px; color: var(--ink-dim);
  text-decoration: none; word-break: break-word;
}}
.sidebar-tree a:hover {{ background: var(--bg-raised); color: var(--ink); }}
.sidebar-tree a.active {{ background: var(--bg-raised); color: var(--accent); font-weight: 600; }}
.sidebar-tree summary {{
  cursor: pointer; padding: 0.28em 0.45em; color: var(--ink); font-weight: 600; list-style: none;
}}
.sidebar-tree summary::-webkit-details-marker {{ display: none; }}
.sidebar-tree summary::before {{ content: "▸ "; color: var(--ink-dim); font-size: 0.75em; }}
.sidebar-tree details[open] > summary::before {{ content: "▾ "; }}

.page-wrap {{ width: 100%; padding: 2rem 1.5rem 4rem; }}
.page-aside {{ width: 100%; padding: 2rem 1.2rem 4rem; font-size: 0.88rem; }}
@media (min-width: 1024px) {{
  .shell-layout.has-toc .page-aside {{ position: sticky; top: 0; height: 100vh; overflow-y: auto; }}
}}

/* overflow-wrap: same reasoning as `code`'s below (see that rule's
comment) -- a heading's text is author-controlled (a page's own H1 is its
path/title, an H2/H3 is whatever the author wrote) with no length limit of
its own, so a single long unbroken token here (e.g. a page path with a
very long segment, up to storage/local.py's own 200-byte-per-segment cap)
can force the whole page wider than the viewport the exact same way an
unbroken <code> span does. Found auditing this: headings were missed when
`code`/`.doc-path`/`.sidebar-tree a` were hardened against this. */
h1, h2, h3 {{ font-family: {_SANS}; line-height: 1.3; font-weight: 700; color: var(--ink); overflow-wrap: anywhere; }}
h1 {{ font-size: 1.85rem; margin: 0 0 0.6rem; }}
h2 {{ font-size: 1.28rem; margin: 1.8rem 0 0.6rem; }}
h3 {{ font-size: 1.08rem; margin: 1.4rem 0 0.5rem; }}

a {{ color: var(--accent); transition: color 0.12s ease, border-color 0.12s ease; }}
a:focus-visible, button:focus-visible, input:focus-visible, textarea:focus-visible, summary:focus-visible {{
  outline: 2px solid var(--accent); outline-offset: 2px;
}}
@media (prefers-reduced-motion: reduce) {{ * {{ transition: none !important; }} }}

.doc-header {{
  display: flex; align-items: baseline; justify-content: space-between; gap: 1rem;
  flex-wrap: wrap; margin-bottom: 0.3rem;
}}
.doc-path {{ font-family: {_MONO}; font-size: 0.82rem; color: var(--ink-dim); word-break: break-all; }}

.version-badge {{
  display: inline-block; font-family: {_MONO}; font-size: 0.78rem; letter-spacing: 0.02em;
  color: var(--accent); border: 1px solid var(--rule); border-radius: 3px; padding: 0.08em 0.55em;
  white-space: nowrap;
}}
/* --accent-solid, not --accent, for both fill and border -- see :root's
comment; a mismatched fill/border blue would look like a rendering glitch. */
.version-badge.head {{ color: var(--accent-ink); background: var(--accent-solid); border-color: var(--accent-solid); }}
.head-tag {{
  font-family: {_MONO}; font-size: 0.66rem; letter-spacing: 0.07em; color: var(--accent);
  border: 1px solid var(--accent); border-radius: 3px; padding: 0.05em 0.4em; margin-right: 0.5em;
}}

.page-aside h2 {{
  font-family: {_MONO}; font-size: 0.78rem; text-transform: uppercase; letter-spacing: 0.06em;
  color: var(--ink-dim); font-weight: 600; margin-top: 1.6rem;
}}
.page-aside h2:first-child {{ margin-top: 0; }}
/* No max-width: article fills the full width .page-wrap gives it (that
column's own width is what the .content-group/.page-wrap flex rules above
control), not a fixed reading-width column floating inside it.
overflow-wrap: anywhere -- same long-unbroken-token failure mode `code`/
headings/.meta/.page-list are already hardened against (see `code`'s own
comment below for the full "forces the whole page wider than the
viewport" explanation), just not yet applied to ordinary body text itself
(paragraphs, list items, table cells, plain link text) -- found auditing
this: those specific elements were hardened one at a time as each was
found, but the general case was never covered. Set once here rather than
repeating it on every text-bearing descendant selector, since `article`
is exactly the boundary of "rendered markdown content" this wiki controls
(vs. e.g. .sidebar-tree/.page-toc, which are this app's own chrome and
already have their own dedicated word-break rules). */
article {{ max-width: none; overflow-wrap: anywhere; }}

/* AxFlow/Nextra's right-hand "on this page" heading nav, built by
routers/views.py's _toc_html from the page's own rendered h2/h3 ids --
the first thing in .page-aside, ahead of the meta/edit-links/Backlinks
sections that are this wiki's own addition on top of that structure (see
view_page). */
.page-toc {{ margin-bottom: 0; }}
.toc-list {{ list-style: none; margin: 0; padding: 0; border-left: 2px solid var(--rule); }}
.toc-list li {{ margin: 0; }}
.toc-list a {{
  display: block; padding: 0.3em 0 0.3em 0.8em; color: var(--ink-dim);
  text-decoration: none; font-size: 0.85rem;
}}
.toc-list a:hover {{ color: var(--accent); }}
.toc-list li.toc-h3 a {{ padding-left: 1.6rem; font-size: 0.82rem; }}

/* --accent-solid, not --accent, for both border and fill -- see :root's
comment (this is the "New page"/"Create this page" button -- fixed white
text on a solid fill). */
.button {{
  display: inline-block; padding: 0.5em 1.1em; border: 1px solid var(--accent-solid); border-radius: 4px;
  background: var(--accent-solid); color: var(--accent-ink) !important; text-decoration: none; font-weight: 600;
}}
.button:hover {{ filter: brightness(1.08); }}

/* var(--diff-del-text), not var(--del) directly -- the same --del-vs-
--bg-raised contrast bug --diff-del-text's own :root comment (see
--diff-add-text/--diff-del-text above) documents fixing for .diff-del,
just never applied to this selector (found auditing this in round 22).
--del (#D73A49, light mode) against --bg-raised (#F5F5F5) measures
4.196:1, just under WCAG AA's 4.5:1 floor for normal text -- and an
unresolved `[[Missing Page]]`-style wikilink's actual link TEXT (not
just an icon/border, which round 16's .callout-danger/-failure/-bug use
of the same --del token on the same backdrop already covers, correctly,
since that's non-text UI only needing 3:1) sits directly on that backdrop
whenever it renders inside a .callout body or a `<th>` (both
`background: var(--bg-raised)`). Dark mode already passes (6.74:1),
unaffected. */
a.wikilink-new {{ color: var(--diff-del-text); }}
/* A non-color cue, not just color, distinguishes "not created yet" from a
resolved wikilink -- render.py's `title="Page not created yet"` tooltip is
sighted-hover-only (not reliably exposed as an accessible name/description
across assistive tech either), and .wikilink's shared border-bottom rule
below applies to both kinds equally, so color alone (red vs default link
color) used to be the only difference a colorblind/low-vision sighted
user, or anyone not hovering, had to go on. */
a.wikilink-new::after {{ content: "+"; font-size: 0.7em; vertical-align: super; margin-left: 0.1em; }}
a.wikilink {{ text-decoration: none; border-bottom: 1px solid var(--rule); }}
a.wikilink:hover {{ border-bottom-color: var(--accent); }}
/* var(--diff-hunk-text), not var(--ink-dim) directly, for both of the next
two rules -- the exact same --ink-dim-vs---bg-raised contrast bug
--diff-hunk-text's own :root comment documents fixing for .diff-hunk
(4.434:1 in light mode, just under WCAG AA's 4.5:1 floor for normal text),
just never applied here (found auditing this in round 21). GFM table
header cells (`th {{ background: var(--bg-raised); }}`, plain standard
markdown, no plugin needed) and .callout bodies (`background:
var(--bg-raised)`, any callout containing a #tag or an embed of a missing
page) both put these two classes directly on that exact backdrop -- the
same reuse-an-existing-darkened-token approach .callout-tip/.callout-success
already take with --diff-add-text below, rather than minting a third
near-identical token for the same underlying color/backdrop pairing. */
a.wikitag {{ text-decoration: none; font-family: {_MONO}; font-size: 0.85em; color: var(--diff-hunk-text); }}
a.wikitag:hover {{ color: var(--accent); }}
.wiki-embed-note {{ font-style: italic; color: var(--diff-hunk-text); }}
img.wiki-embed-image {{ max-width: 100%; border-radius: 4px; }}
/* Bare `img`, not just `img.wiki-embed-image`: standard CommonMark image
syntax (`![alt](url)`) is handled by mistune's own built-in inline image
rendering, a completely separate code path from render.py's
_make_embed_renderer (which is what actually emits the `wiki-embed-image`
class, and only for Obsidian's `![[Page Name]]` embed syntax) -- so a
plain markdown image had zero CSS coverage and could overflow the
viewport on narrow screens (found auditing this). */
article img {{ max-width: 100%; }}

/* display: block + overflow-x: auto (rather than wrapping in an extra div
render.py would have to inject) is the standard trick for a table that can
independently scroll instead of forcing its column wider than the shell
grid track lets it be -- same "content must not be able to blow out the
layout" concern min-width: 0 addresses above, just for a case overflow-x
alone can't catch (a <table> isn't a scroll container by default even
with overflow-x set, unlike <pre>). */
table {{
  display: block; overflow-x: auto; border-collapse: collapse; width: 100%; margin: 1rem 0; font-size: 0.95rem;
}}
th, td {{ border: 1px solid var(--rule); padding: 0.4em 0.7em; text-align: left; }}
th {{ background: var(--bg-raised); font-weight: 600; }}

/* Same "can't be allowed to blow out the layout" concern as `table`
above -- block math (`$$...$$`, mistune's math plugin emits
`<div class="math">...</div>`, see render.py) gets rendered client-side by
KaTeX (templates.KATEX_HEAD), whose own CSS keeps a wide formula/matrix on
one line (`white-space: nowrap` on `.katex-display > .katex`) rather than
wrapping it -- so without an overflow-x:auto container of our own, a wide
enough formula forces the whole page wider than the viewport, exactly
like an un-contained table/code block would (found auditing this: table
and pre/code already got this treatment, math didn't). Scoped to block
math specifically (`div.math`, not the inline `span.math` mistune also
emits) -- inline math flows with surrounding text and isn't a candidate
for its own scroll container the way a block-level formula is. */
div.math {{ overflow-x: auto; }}

pre {{
  overflow-x: auto; padding: 0.9rem 1rem; border: 1px solid var(--rule); border-radius: 5px;
  background: var(--bg-raised); font-size: 0.85rem;
}}
/* overflow-wrap: an inline <code> span (an env var name, a long unbroken
identifier) has no spaces for the browser's normal line-breaking to use,
so without this it's treated as one unbreakable word -- harmless at
desktop widths where a column has room, but on real phone widths
(~320-430px) it forces the whole page wider than the viewport, which
pans/horizontally-scrolls the entire body instead of just wrapping that
one span. `pre` doesn't need this -- it already has its own overflow-x:
auto (directly above) so a long code *block* scrolls in place instead. */
code {{ font-family: {_MONO}; overflow-wrap: anywhere; }}
:not(pre) > code {{ background: var(--bg-raised); padding: 0.1em 0.35em; border-radius: 3px; font-size: 0.88em; }}

.callout {{
  border-left: 3px solid var(--rule); border-radius: 4px; padding: 0.7em 1em; margin: 1.1em 0;
  background: var(--bg-raised);
}}
.callout-title {{ font-weight: 600; margin-bottom: 0.35em; display: flex; align-items: center; gap: 0.5em; }}
.callout-body > :last-child {{ margin-bottom: 0; }}
.callout-note .callout-title::before, .callout-info .callout-title::before,
.callout-abstract .callout-title::before, .callout-todo .callout-title::before {{ content: "○"; color: var(--accent); }}
/* color: var(--diff-add-text), not var(--add) -- see that token's own
:root comment for the general reasoning (a color needs its own darkened
value when it's checked against --bg-raised, not the plain page
background). Specific to this selector: --add measures only 2.87:1
against .callout's own --bg-raised backdrop, below WCAG 1.4.11's 3:1
floor for non-text UI content (this icon glyph, and the border below) --
found auditing this in round 16; --del's own identical callout use
(.callout-danger/.callout-failure/.callout-bug, below) happens to pass
at 4.20:1 by coincidence (red starts darker than green at the same
nominal brightness), so only --add's callout use needed this. Reusing
--diff-add-text here rather than minting a third near-duplicate darkened-
green token: it already exists for the *identical* underlying
requirement (a --add-hued color that passes contrast against
--bg-raised), just for a different selector -- one value, two
call sites, instead of two values that would need to be kept in sync by
hand. */
.callout-tip .callout-title::before,
.callout-success .callout-title::before {{ content: "✓"; color: var(--diff-add-text); }}
.callout-warning .callout-title::before,
.callout-question .callout-title::before {{ content: "△"; color: var(--warn); }}
.callout-danger .callout-title::before, .callout-failure .callout-title::before,
.callout-bug .callout-title::before {{ content: "✕"; color: var(--del); }}
.callout-example .callout-title::before, .callout-quote .callout-title::before {{ content: "❝"; color: #8e6fce; }}
.callout-note {{ border-color: var(--accent); }}
/* var(--diff-add-text), not var(--add) -- see the identical icon-color fix
above (this selector's own comment) for why. */
.callout-tip, .callout-success {{ border-color: var(--diff-add-text); }}
.callout-warning, .callout-question {{ border-color: var(--warn); }}
.callout-danger, .callout-failure, .callout-bug {{ border-color: var(--del); }}
.callout-example, .callout-quote {{ border-color: #8e6fce; }}
details.callout summary {{ cursor: pointer; list-style: none; }}
details.callout summary::-webkit-details-marker {{ display: none; }}
details.callout summary::marker {{ content: ""; }}
details.callout summary::before {{ content: "▸ "; color: var(--ink-dim); font-size: 0.8em; }}
details.callout[open] summary::before {{ content: "▾ "; }}

/* overflow-wrap: these lists render page paths via _page_link() (views.py)
as plain <a> text -- the same path data that already gets word-break:
break-all when shown via .doc-path on the current page's own header, but
was missed here (a path can be up to 400 UTF-8 bytes total / 200 bytes for
a single slash-free segment, see storage/local.py's _MAX_PATH_BYTES/
_MAX_SEGMENT_BYTES). */
.page-list, .backlinks {{ list-style: none; padding-left: 0; margin: 1rem 0; overflow-wrap: anywhere; }}
.page-list li {{
  display: flex; align-items: baseline; gap: 0.6rem; flex-wrap: wrap;
  padding: 0.5em 0; border-bottom: 1px solid var(--rule);
}}
.page-list li:last-child {{ border-bottom: none; }}
.backlinks li {{ padding: 0.25em 0; }}
/* overflow-wrap: renders author/commit-message text (views.py's
_meta_text), neither of which has a whitespace requirement -- author comes
from the X-Wiki-Author request header (dependencies.py, length-capped but
still just one long token if someone types it that way) and message allows
up to 2000 chars (schemas.py). Same "long unbroken token forces the page
wider than the viewport" failure mode `code`/headings above are hardened
against. */
.meta {{ color: var(--ink-dim); font-size: 0.85em; font-family: {_MONO}; overflow-wrap: anywhere; }}
.empty-state {{ color: var(--ink-dim); font-style: italic; }}

.delta-spine {{ list-style: none; padding: 0; margin: 1.2rem 0; position: relative; }}
.delta-spine::before {{
  content: ""; position: absolute; left: 0.42rem; top: 0.7rem; bottom: 0.7rem;
  width: 1px; background: var(--rule);
}}
.delta-node {{
  position: relative; padding: 0.55rem 0 0.55rem 1.6rem;
  display: flex; align-items: baseline; gap: 0.6rem; flex-wrap: wrap;
}}
/* opacity: calc(1 - var(--fade, 0)) lives on the dot marker only, not on
.delta-node itself -- it used to be on the whole row, which faded the row's
*actual text* (.meta's author/date/message, the version link) right along
with it. --ink-dim (.meta's color) only measures 4.83:1/7.80:1 against the
page background to begin with (light/dark) -- already barely above WCAG
AA's 4.5:1 floor for normal text -- so at the fade's own 0.5 cap (routers/
views.py's `fade = min(i * 0.09, 0.5)`) that dropped to just 1.98:1/2.71:1,
badly failing, for every history entry more than ~5 versions from HEAD
(found auditing this in round 11: this directly contradicted the code
comment directly above, in views.py, which claims the cap keeps old
entries "legible" -- solving for the max opacity that would have kept
--ink-dim at 4.5:1 comes out to roughly 0.02, i.e. there is no cap that
both fades meaningfully *and* keeps this text legible). The dot marker
carries the same "further from HEAD" visual signal on its own -- it's
purely decorative (no information a low-vision or non-visual user would
lose by it dimming; the real information -- version, author, date,
message -- stays in the row's text, now always at full opacity/contrast
regardless of distance from HEAD. */
.delta-node::before {{
  content: ""; position: absolute; left: 0; top: 0.95rem; width: 7px; height: 7px;
  border-radius: 50%; background: var(--accent); box-shadow: 0 0 0 3px var(--bg);
  opacity: calc(1 - var(--fade, 0));
}}

.diff-form {{
  display: flex; gap: 0.8rem; align-items: center; margin: 1.2rem 0; font-size: 0.88rem;
  color: var(--ink-dim); flex-wrap: wrap;
}}
.diff-form input {{
  width: 5rem; font-family: {_MONO}; padding: 0.35em 0.5em; border: 1px solid var(--control-border);
  border-radius: 4px; background: var(--bg); color: var(--ink);
}}
.diff-form button {{
  padding: 0.4em 0.9em; border: 1px solid var(--control-border); border-radius: 4px; background: var(--bg-raised);
  color: var(--ink); cursor: pointer; font-family: inherit;
}}
.diff-form button:hover {{ border-color: var(--accent); color: var(--accent); }}

.diff-view {{ font-family: {_MONO}; font-size: 0.85rem; line-height: 1.5; }}
/* color: var(--diff-add-text)/var(--diff-del-text), not var(--add)/var(--del)
directly -- see those tokens' own :root comment above for why this specific
text-on-tinted-background pairing needs its own darkened values. */
.diff-add {{
  display: block; background: var(--add-bg); color: var(--diff-add-text); padding: 0 0.4em; margin: 0 -0.4em;
}}
.diff-del {{
  display: block; background: var(--del-bg); color: var(--diff-del-text); padding: 0 0.4em; margin: 0 -0.4em;
}}
/* color: var(--diff-hunk-text), not var(--ink-dim) directly -- see that
token's own :root comment above for why this backdrop needs its own value. */
.diff-hunk {{ display: block; color: var(--diff-hunk-text); }}

textarea.wiki-editor {{
  width: 100%; min-height: 60vh; box-sizing: border-box; font-family: {_MONO}; font-size: 0.92rem;
  line-height: 1.6; padding: 1rem; border: 1px solid var(--control-border); border-radius: 5px;
  background: var(--bg-raised); color: var(--ink); resize: vertical;
}}
.wiki-toolbar {{ margin: 0.9rem 0; display: flex; gap: 0.6rem; align-items: center; flex-wrap: wrap; }}
.wiki-toolbar input[type="text"] {{
  flex: 1; min-width: 12rem; padding: 0.5em 0.7em; border: 1px solid var(--control-border); border-radius: 4px;
  background: var(--bg); color: var(--ink); font-family: inherit;
}}
/* --accent-solid, not --accent -- see :root's comment (this is the edit
page's "Save" button). */
.wiki-toolbar button {{
  padding: 0.5em 1.1em; border: 1px solid var(--accent-solid); border-radius: 4px;
  background: var(--accent-solid); color: var(--accent-ink); font-weight: 600; cursor: pointer;
}}
.wiki-toolbar button:hover {{ filter: brightness(1.08); }}
.wiki-toolbar a {{ color: var(--ink-dim); text-decoration: none; }}
.wiki-toolbar a:hover {{ color: var(--accent); }}

/* Cytoscape.js renders into this div itself (a <canvas> it manages), so —
unlike the old hand-rolled SVG graph — there are no .graph-edge/.graph-node
child-element selectors here; node/edge appearance is a Cytoscape
stylesheet passed in JS (see routers/views.py's _GRAPH_SCRIPT), not CSS. */
.wiki-graph {{
  width: 100%; height: 560px; display: block; position: relative;
  border: 1px solid var(--rule); border-radius: 5px; background: var(--bg-raised);
}}
.graph-legend {{ display: flex; gap: 1.3rem; margin: 0.7rem 0 1.2rem; font-size: 0.82rem; color: var(--ink-dim); }}
.graph-legend span {{ display: inline-flex; align-items: center; gap: 0.4em; }}
.graph-legend .dot {{ width: 8px; height: 8px; border-radius: 50%; background: var(--accent); display: inline-block; }}
.graph-legend .dot.unresolved {{
  background: none; border: 1.4px dashed var(--del); box-sizing: border-box;
}}
.graph-legend .dot.tag {{ background: var(--ink-dim); border-radius: 2px; transform: rotate(45deg); }}

/* Same collapsed-by-default <details> pattern as .sidebar-tree/.callout
above -- a plain-links alternative to the canvas above, for keyboard/
screen-reader navigation (the canvas only responds to a mouse/touch tap
gesture, see _GRAPH_SCRIPT's cy.on("tap", ...), with no keyboard
equivalent -- found auditing this). */
.graph-fallback-list {{ margin: 1rem 0; font-size: 0.9rem; }}
.graph-fallback-list summary {{ cursor: pointer; color: var(--ink-dim); }}
.graph-fallback-list summary::-webkit-details-marker {{ display: none; }}
.graph-fallback-list summary::before {{ content: "▸ "; font-size: 0.75em; }}
.graph-fallback-list[open] summary::before {{ content: "▾ "; }}
.graph-fallback-list h3 {{ font-size: 0.9rem; margin: 0.9rem 0 0.3rem; }}
.graph-fallback-list ul {{ list-style: none; padding-left: 0; margin: 0; overflow-wrap: anywhere; }}
.graph-fallback-list li {{ padding: 0.15em 0; }}

.graph-toolbar {{
  display: flex; gap: 1rem; align-items: center; flex-wrap: wrap;
  margin: 0.9rem 0; font-size: 0.85rem; color: var(--ink-dim);
}}
.graph-toolbar input[type="text"] {{
  flex: 1; min-width: 12rem; padding: 0.4em 0.7em; border: 1px solid var(--control-border); border-radius: 4px;
  background: var(--bg); color: var(--ink); font-family: inherit; font-size: inherit;
}}
.graph-toolbar label {{ display: inline-flex; align-items: center; gap: 0.4em; white-space: nowrap; }}
.graph-toolbar .graph-slider {{ display: inline-flex; align-items: center; gap: 0.5em; }}
.graph-toolbar input[type="range"] {{ width: 6rem; }}
.graph-toolbar button {{
  padding: 0.35em 0.8em; border: 1px solid var(--control-border); border-radius: 4px; background: var(--bg-raised);
  color: var(--ink); cursor: pointer; font-family: inherit; font-size: inherit;
}}
.graph-toolbar button:hover {{ border-color: var(--accent); color: var(--accent); }}
.graph-focus-banner {{
  display: flex; gap: 0.6em; align-items: baseline; margin: 0.5rem 0 0; font-size: 0.85rem; color: var(--ink-dim);
}}
/* overflow-wrap: wraps the page path graph_view()'s focus banner puts
inside this <strong> ("Local graph around ...") -- same long-unbroken-
path-segment risk _page_link()'s plain <a> already has via .page-list/
.backlinks below, just not yet hardened here. */
.graph-focus-banner strong {{ color: var(--ink); font-family: {_MONO}; font-weight: 600; overflow-wrap: anywhere; }}
"""


# Pinned exact version + Subresource Integrity hashes (fetched from
# https://katex.org/docs/browser, KaTeX 0.18.1) so a compromised CDN can't
# silently swap in malicious JS/CSS -- the browser refuses to run/apply
# anything that doesn't hash-match. This is the one place this project
# reaches out to an external service at *render* time (not from the
# server -- from the viewer's own browser) — a deliberate, documented
# exception to the "no external services" principle (see docs/SPEC.md
# §5.3.2's Tier 3 math note): rendering LaTeX server-side without a heavy
# dependency isn't practical, and injecting these tags is genuinely a
# single `<script>`/`<link>` pair, not a JS framework or build step.
# Only included on pages that actually use math (see routers/views.py) —
# most pages pay nothing for this.
#
# `renderMathInElement(...)` is scoped to `#page-content` (the `<article>`
# wrapping this page's own rendered markdown, see routers/views.py's
# view_page()), NOT the unscoped `document.body` this originally shipped
# with -- found auditing this in round 28. This app has no auth (render.py's
# own comments: "this app has no real auth"), and page-path validation
# (storage/local.py's `_normalize_rel_path`) places essentially no
# character restriction beyond control chars/length/`.`/`..` segments --
# `$`, `\\`, `(`, `)`, `[`, `]` (KaTeX's default delimiters: `$$...$$`,
# `\\(...\\)`, `\\[...\\]`) are all legal in a page path. Any anonymous
# client could therefore create a page literally named e.g. `$$oops$$.md`,
# and `document.body` scanning would reach that page's own literal name
# EVERYWHERE it appears verbatim in the DOM outside the actual math span
# it's meant for -- most consequentially the sidebar's full page tree
# (`_sidebar_html`/`_render_sidebar_tree`, present on every screen and
# listing every page path in the wiki), present on any OTHER page that
# happens to load KaTeX (i.e. any page that legitimately contains real
# math). The escaped page name is only HTML-escaped (`&`/`<`/`>`/`"`/`'`),
# not KaTeX-delimiter-escaped, so KaTeX would attempt to parse it as LaTeX
# there too -- visually corrupting that unrelated page's own navigation
# entry (garbled math-styled text, or a red parse-error box) for every
# visitor who views any math-containing page, for as long as the
# offending page exists. Scoping to `#page-content` -- the ONE element
# that can ever actually contain a real `class="math"` span this server
# itself rendered -- closes this off entirely: nothing outside the
# article (sidebar, doc-header, TOC, backlinks) is ever handed to KaTeX,
# matching this feature's own stated intent. `document.getElementById(...)`
# guarded with `&&`, not asserted unconditionally -- if a future call site
# ever reuses this constant without the matching wrapper id, the safe
# failure mode is "math doesn't render there" (silently does nothing),
# not "silently falls back to re-scanning the whole document again".
KATEX_HEAD = """
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@0.18.1/dist/katex.min.css"
      integrity="sha384-1vdNCNel6Tx/NQa8IR1mGOGKsbGreCkOPfbtPPnUURJ5Tu2PRVfQ/7KLZC+Pi1p1" crossorigin="anonymous">
<script defer src="https://cdn.jsdelivr.net/npm/katex@0.18.1/dist/katex.min.js"
        integrity="sha384-ycJ6GAwiS15LoUPipwJOrWTvkUHl/YqELValBwI5I4awP1EeEQJYarj+w85ntcz7"
        crossorigin="anonymous"></script>
<script defer src="https://cdn.jsdelivr.net/npm/katex@0.18.1/dist/contrib/auto-render.min.js"
        integrity="sha384-bjyGPfbij8/NDKJhSGZNP/khQVgtHUE5exjm4Ydllo42FwIgYsdLO2lXGmRBf5Mz" crossorigin="anonymous"
        onload="var el=document.getElementById('page-content'); if (el) { renderMathInElement(el); }"></script>
"""


def page_shell(title: str, body: str, *, extra_head: str = "", sidebar: str = "", toc: str = "") -> str:
    """`title` is escaped here; `body`/`extra_head`/`sidebar`/`toc` are
    trusted HTML from the caller.

    `sidebar` and `toc`, when given, render as a left and right column
    flanking `body` -- the AxFlow/Nextra docs-site structure (left page
    tree + content + a per-page right "on this page"/backlinks rail, see
    routers/views.py's `_sidebar_html`/`_toc_html`) this shell follows.
    Both optional, but for different reasons: `sidebar` is built the same
    way (`_sidebar_html(storage, ...)`) at every route in views.py,
    including its own error branches, and is always non-empty as long as
    `storage.list_page_paths()` can run -- the param stays optional only so
    a hypothetical future caller with no storage in scope at all still
    degrades to the old single-column layout instead of rendering an empty
    nav. (Deliberately not pinning an exact call-site count here the way an
    earlier version of this docstring did -- that number drifted out of
    sync with views.py almost immediately and was worse than no number at
    all.) `toc`, on the other hand, really is view_page-only (its own
    headings + backlinks -- no other screen has either), so every other
    route simply never passes one.
    See _CSS's `.shell-layout`/`.content-group` comment for why
    `page-wrap`+`toc` are wrapped in an extra `.content-group` div here
    rather than `toc` nesting inside `body` (the original version of this).
    """
    sidebar_html = f'<nav class="sidebar" aria-label="Pages">{sidebar}</nav>' if sidebar else ""
    toc_html = f'<aside class="page-aside">{toc}</aside>' if toc else ""
    layout_class = "shell-layout"
    if sidebar:
        layout_class += " has-sidebar"
    if toc:
        layout_class += " has-toc"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)}</title>
<style>{_CSS}</style>
{extra_head}
</head>
<body>
<a class="skip-link" href="#main-content">Skip to content</a>
<header class="site-header">
<div class="site-header-inner">
  <a class="wordmark" href="/wiki"><span class="tag">.srcs</span> wiki</a>
  <nav class="site-nav" aria-label="Site">
    <a href="/wiki">All pages</a>
    <a href="/recent-changes-page">Recent changes</a>
    <a href="/graph-page">Graph</a>
  </nav>
</div>
</header>
<div class="{layout_class}">
{sidebar_html}
<main id="main-content" class="content-group" tabindex="-1">
<div class="page-wrap">
{body}
</div>
{toc_html}
</main>
</div>
</body>
</html>
"""


def error_page(status_code: int, detail: str, *, sidebar: str = "") -> str:
    return page_shell(f"Error {status_code}", f"<h1>Error {status_code}</h1><p>{escape(detail)}</p>", sidebar=sidebar)


def version_badge(version: str, *, head: bool = False) -> str:
    css_class = "version-badge head" if head else "version-badge"
    # An empty `version` -- storage/local.py's own established "live file
    # present, no history yet" shape (see routers/views.py's `_meta_text()`
    # own comment on this exact state, applying identically here since
    # both are populated from the same `PageInfo`/`_head_meta()` source)
    # -- found auditing this in round 43: before this fix, this rendered
    # as a bare, content-less `<span class="version-badge">v</span>`, a
    # single stray "v" with no version number after it, on every
    # wiki-wide listing screen and the page's own header.
    if not version:
        return f'<span class="{css_class}">unversioned</span>'
    return f'<span class="{css_class}">v{escape(version)}</span>'


def json_for_script(value: object) -> str:
    """JSON-encodes `value` for safe embedding inside an inline `<script>` block.

    `json.dumps` alone is NOT enough, even though its output is always a
    syntactically valid JS literal: browsers scan `<script>` raw-text
    content for the literal byte sequence `</script` at the HTML-tokenizer
    level, *before and independent of* JS parsing. A value containing that
    sequence closes the script element early and lets an attacker inject
    arbitrary following markup, executed as new HTML/JS — a real, reflected
    XSS this project's own review caught (a page path containing
    `</script><img src=x onerror=...>` closed the edit page's script block
    early and ran the payload; page paths are otherwise unrestricted in
    which characters they may contain — see LocalFileStorage._normalize_rel_path).

    Escaping `<`/`>`/`&` as their `\\uXXXX` JS-unicode-escape equivalents
    (valid anywhere inside a JS string literal) neutralizes the raw
    `</script`/`<!--`/`&`-based sequences a browser's tokenizer looks for,
    while leaving the *value* JS ultimately parses back out unchanged. This
    is the same scheme Django's `json_script` template filter uses.

    U+2028/U+2029 (LINE/PARAGRAPH SEPARATOR) are also escaped explicitly,
    even though Python's `json.dumps` already `\\u`-escapes them today via
    its default `ensure_ascii=True` (verified: unlike JavaScript's own
    `JSON.stringify`, which does NOT escape non-ASCII by default and is the
    usual source of this particular gap in other languages/frameworks).
    Escaping them here too means this function's safety doesn't silently
    depend on that stdlib default never changing at a call site — e.g. a
    future `json.dumps(value, ensure_ascii=False)` elsewhere reusing this
    pattern wouldn't reopen the hole.
    """
    encoded = json.dumps(value)
    return (
        encoded.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace(" ", "\\u2028")
        .replace(" ", "\\u2029")
    )
