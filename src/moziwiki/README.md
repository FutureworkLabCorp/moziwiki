# MoziWiki

A small wiki server over a folder of Markdown files. There is no database and no build step: pages stay plain files, and history is kept in **git**, in **RCS** files as [MoniWiki](https://github.com/wkpark/moniwiki) does, or in [SimpleRCS](https://github.com/wkpark/SimpleRCS) files.

- Opens a GitHub Wiki checkout as it is: `[text](Page)`, `[[text|Page]]`, relative images.
- Reads Obsidian Markdown: `[[wikilinks]]`, aliases, embeds, callouts, block references, tags, math and Mermaid diagrams.
- Macros such as `<<TitleIndex()>>` and `<<RecentChanges(10)>>`, and your own as one Python file each.
- History, diffs, backlinks, recent changes, link graph, page names that complete as you type, and full-text search.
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

**There is no login.** Anyone who can reach the server can read and edit every page, so keep it on localhost or behind a proxy that authenticates. Run a single worker: page locks are held per process.

## History

`WIKI_ENGINE` says what keeps it. Pages are `folder/page.md` with any of them, and the screens and the API are the same.

| `WIKI_ENGINE` | Where history is kept | Needs |
|---|---|---|
| `git` | One commit per save. Opens a GitHub Wiki as it is | git, and a folder that is the top of a repository (`git init` a new one first) |
| `rcs` | `folder/RCS/page.md,v`, through the GNU RCS commands `ci` and `co` | GNU RCS |
| `rcslite` | The same files, read and written in Python | nothing |
| `srcs` | `.srcs/folder/page.md.srcs`, SimpleRCS files | nothing |

```bash
WIKI_ENGINE=rcslite WIKI_ROOT=./my-wiki python -m uvicorn moziwiki.main:app
cd my-wiki && rlog page.md    # the RCS commands work on the same files
```

With `auto`, the default, the history the folder already has decides: `.srcs`, then RCS files (opened with `rcslite`), then a git repository. A folder without any gets `srcs`.

This is what `version_class` does in MoniWiki. `rcs` and `rcslite` follow its `RCS` and `RcsLite`: the files are in the same place, `WIKI_RCS_DIR` is its `rcs_dir`, and the author is read from the `address;;name;;message` that MoniWiki logs. New versions put the name in the log, as `;;name;;message`, only when RCS cannot take it as an author, such as one with a space or in Hangul. Pages have to be `.md` files, so a MoniWiki data folder does not open directly.

To move a git wiki to RCS or SimpleRCS with its history, use `scripts/export_rcs.py` or `scripts/export_srcs.py` from [the repository](https://github.com/FutureworkLabCorp/moziwiki).

## Settings

Settings are environment variables, also read from `.env` in the working directory.

| Variable | Default | Meaning |
|---|---|---|
| `WIKI_ROOT` | `./wiki_data` | Folder that holds the pages |
| `WIKI_ENGINE` | `auto` | What keeps [history](#history): `git`, `rcs`, `rcslite` or `srcs` |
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
| `<<TitleSearch(plan b)>>` | Pages with every one of the words in their name; half a Hangul syllable or its initial is enough |
| `<<RecentChanges(10)>>` | The pages changed last, by day |
| `<<LikePages(Plan-B)>>` | Pages whose name starts or ends with the same word |
| `<<PageCount()>>` | How many pages there are |
| `<<PageTree(20)>>` | The pages under their folders, `Home` or `FrontPage` first. Folded, and no more than the number, as in the right column; without one, open and all of them |
| a ```` ```table ```` fence | Comma-separated lines as a table, the first one its headings |

A plugin is one file in `WIKI_PLUGIN_DIR`, called by the file's name. `macro` answers `<<Hello(...)>>`; `processor` gets the text of a ```` ```Hello ```` fence; `action` answers `/wiki/<page>?action=Hello`. A file may have all three.

```python
# Hello.py
def macro(wiki, args):
    return f"Hello **{args}**, this is [[{wiki.path}]]."


def action(wiki, params):
    return macro(wiki, params.get("value", ""))
```

`?action=LikePages` and `?action=Rss` come with the wiki, and so do the two searches, `/wiki?action=TitleSearch&value=plan` by name and `/wiki?action=FullSearch&value=plan` in the text. Asked of `/wiki`, an action is about no page and `wiki.path` is empty. Your own `TitleSearch.py` takes over the header's search, so give it an `action`: without one the search only opens the front page. What an action returns is shown in the wiki's own layout, except a `fastapi.Response`, which is sent as it is. An action must only read, because following a link is enough to run it. Math, mermaid diagrams and Office previews are not drawn there. `wiki.site` is the wiki's address, for links that are read elsewhere. It comes from the request, so a proxy in front has to pass `Host` and `X-Forwarded-Proto`, and unless the wiki sees it at `127.0.0.1`, the address it is seen at has to be in the environment variable `FORWARDED_ALLOW_IPS`. For a proxy on the host of a wiki in Docker, that is the gateway of the Docker network, such as `172.17.0.1`. uvicorn reads it, not the wiki, so outside compose a line in `.env` does nothing.

What it returns is Markdown. For HTML, return `markupsafe.Markup`, and put values in with `Markup("<b>{}</b>").format(value)`, which escapes them. `wiki` has `pages`, `changes`, `path`, `storage` and `link(path)`. A macro that shows a list goes on a line of its own, or alone in a paragraph of a quote or list item. Restart the server after changing a plugin.

## Themes

A theme is the folder `WIKI_THEME_DIR` names. `static/theme.css` is linked after the wiki's own stylesheet, whose variables (`--accent`, `--bg`, ...) it can set again, and the rest of `static/` is served under `/theme/`. A Jinja template named like [a built-in one](https://github.com/FutureworkLabCorp/moziwiki/tree/main/src/moziwiki/moziwiki/templates) replaces it. The built-in one stays available as `default/<name>`, so `base.html`, the shell of every screen, needs only the blocks it changes: `theme_head`, `header`, `wordmark`, `nav`, `page_tools` (the icons for backlinks and the graph, on a page), `color_scheme` (the light or dark choice), `sidebar`, `footer`.

```jinja
{% extends "default/base.html" %}
{% block wordmark %}<a class="wordmark" href="/wiki">Our wiki</a>{% endblock %}
{% block nav %}{{ super() }} <a href="/wiki/Help">Help</a>{% endblock %}
```

A template calls a plugin's macro as `{{ macro("RecentChanges", "5") }}`, which shows what `<<RecentChanges(5)>>` shows in a page. In the shell it runs on every screen, and `RecentChanges` reads the history of every page; Markdown with a link by an alias, or to a page not written yet, reads every page. Do not count on math, mermaid diagrams or Office previews there, whose scripts load only when the page needs them, and use `TitleIndex` once per screen. The page list in the right column is `{{ macro("PageTree", "20") }}`.

Edits to a file show on reload; restart the server after adding a template or creating `static/`. It does not start when a template at the top of the folder has a syntax error. Templates can run code, so keep the folder to people you trust with the server.

## License

Apache-2.0. The package bundles Cytoscape.js and Mermaid, both MIT.
