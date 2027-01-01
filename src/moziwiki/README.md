# MoziWiki

A small wiki server over a folder of Markdown files. There is no database and no build step: pages stay plain files, and history is kept in git, in RCS files or in per-page [SimpleRCS](https://github.com/wkpark/SimpleRCS) files.

- Opens a GitHub Wiki checkout as it is: `[text](Page)`, `[[text|Page]]`, relative images.
- Reads Obsidian Markdown: `[[wikilinks]]`, aliases, embeds, callouts, block references, tags, math and Mermaid diagrams.
- Macros such as `<<TitleIndex()>>` and `<<RecentChanges(10)>>`, and your own as one Python file each.
- History, diffs, backlinks, recent changes, link graph and full-text search.
- A browser editor with live preview, a JSON API, and an optional MCP server for AI agents.

## Run

Requires Python 3.11 or later.

```bash
pip install moziwiki
moziwiki ./my-wiki
# http://localhost:8000
```

Or without installing it: `uvx moziwiki ./my-wiki`. `--port` and `--host` change where it listens; by default only this machine can reach it.

To serve a GitHub Wiki, clone it and open the clone. Each save, move, delete or upload becomes one local commit; pulling and pushing are up to you.

```bash
git clone https://github.com/OWNER/REPO.wiki.git
moziwiki ./REPO.wiki
```

To copy a git wiki, history included, into a folder with RCS (`RCS/<page>.md,v`) or SimpleRCS history, use `scripts/export_rcs.py` or `scripts/export_srcs.py` from [the repository](https://github.com/FutureworkLabCorp/moziwiki).

**There is no login.** Anyone who can reach the server can read and edit every page, so keep it on localhost or behind a proxy that authenticates. Run a single worker: page locks are held per process.

## Settings

Settings are environment variables, also read from `.env` in the working directory.

| Variable | Default | Meaning |
|---|---|---|
| `WIKI_ROOT` | `./wiki_data` | Folder that holds the pages |
| `WIKI_ENGINE` | `auto` | What keeps history: `srcs` (SimpleRCS), `git`, `rcs` (the GNU RCS commands), `rcslite` (the same files, in Python), or `auto` (whichever the folder already has, else `srcs`) |
| `WIKI_RCS_DIR` | `RCS` | Name of the folder that holds RCS files, beside the pages |
| `WIKI_DEFAULT_AUTHOR` | `anonymous` | Author of an edit saved without a name; `Name <mail>` is accepted |
| `WIKI_PLUGIN_DIR` | unset | Folder of your own plugins, outside `WIKI_ROOT` |
| `WIKI_THEME_DIR` | unset | Folder of your own theme, outside `WIKI_ROOT` |
| `WIKI_ALLOW_UPLOAD` | `true` | Whether attachments can be uploaded |
| `WIKI_MCP_TOKEN` | unset | Mounts the MCP server at `/mcp` when set |

[All settings](https://github.com/FutureworkLabCorp/moziwiki/blob/main/.env.example)

## Plugins

| In a page | Shows |
|---|---|
| `<<TitleIndex()>>`, `<<TitleIndex(A)>>` | Every page under its first letter, or one letter's |
| `<<PageList(Plan)>>` | Pages with `Plan` in their name |
| `<<RecentChanges(10)>>` | The pages changed last, by day |
| `<<LikePages(Plan-B)>>` | Pages whose name starts or ends with the same word |
| `<<PageCount()>>` | How many pages there are |
| `<<PageTree()>>` | Every page under its folder, as in the left column |
| a ```` ```table ```` fence | Comma-separated lines as a table, the first one its headings |

A plugin is one file in `WIKI_PLUGIN_DIR`, called by the file's name. `macro` answers `<<Hello(...)>>`; `processor` gets the text of a ```` ```Hello ```` fence; `action` answers `/wiki/<page>?action=Hello`. A file may have all three.

```python
# Hello.py
def macro(wiki, args):
    return f"Hello **{args}**, this is [[{wiki.path}]]."


def action(wiki, params):
    return macro(wiki, params.get("value", ""))
```

`?action=LikePages` and `?action=Rss` come with the wiki. What an action returns is shown in the wiki's own layout, except a `fastapi.Response`, which is sent as it is. An action must only read, because following a link is enough to run it. Math, mermaid diagrams and Office previews are not drawn there. `wiki.site` is the wiki's address, for links that are read elsewhere. It comes from the request, so a proxy in front has to pass `Host` and `X-Forwarded-Proto`, and unless the wiki sees it at `127.0.0.1`, the address it is seen at has to be in the environment variable `FORWARDED_ALLOW_IPS`. For a proxy on the host of a wiki in Docker, that is the gateway of the Docker network, such as `172.17.0.1`. uvicorn reads it, not the wiki, so outside compose a line in `.env` does nothing.

What it returns is Markdown. For HTML, return `markupsafe.Markup`, and put values in with `Markup("<b>{}</b>").format(value)`, which escapes them. `wiki` has `pages`, `changes`, `path`, `storage` and `link(path)`. A macro that shows a list goes on a line of its own, or alone in a paragraph of a quote or list item. Restart the server after changing a plugin.

## Themes

A theme is the folder `WIKI_THEME_DIR` names. `static/theme.css` is linked after the wiki's own stylesheet, whose variables (`--accent`, `--bg`, ...) it can set again, and the rest of `static/` is served under `/theme/`. A Jinja template named like [a built-in one](https://github.com/FutureworkLabCorp/moziwiki/tree/main/src/moziwiki/moziwiki/templates) replaces it. The built-in one stays available as `default/<name>`, so `base.html`, the shell of every screen, needs only the blocks it changes: `theme_head`, `header`, `wordmark`, `nav`, `sidebar`, `footer`.

```jinja
{% extends "default/base.html" %}
{% block wordmark %}<a class="wordmark" href="/wiki">Our wiki</a>{% endblock %}
{% block nav %}{{ super() }} <a href="/wiki/Help">Help</a>{% endblock %}
```

A template calls a plugin's macro as `{{ macro("RecentChanges", "5") }}`, which shows what `<<RecentChanges(5)>>` shows in a page. In the shell it runs on every screen, and `RecentChanges` reads the history of every page; Markdown with a link by an alias, or to a page not written yet, reads every page. Do not count on math, mermaid diagrams or Office previews there, whose scripts load only when the page needs them, and use `TitleIndex` once per screen. The left column is `{{ macro("PageTree") }}`.

Edits to a file show on reload; restart the server after adding a template or creating `static/`. It does not start when a template at the top of the folder has a syntax error. Templates can run code, so keep the folder to people you trust with the server.

## License

Apache-2.0. The package bundles Cytoscape.js and Mermaid, both MIT.
