# MoziWiki

A small wiki server over a folder of Markdown files. There is no database and no build step: pages stay plain files, and history is kept in git, in RCS files or in per-page [SimpleRCS](https://github.com/wkpark/SimpleRCS) files.

- Opens a GitHub Wiki checkout as it is: `[text](Page)`, `[[text|Page]]`, relative images.
- Reads Obsidian Markdown: `[[wikilinks]]`, aliases, embeds, callouts, block references, tags, math and Mermaid diagrams.
- History, diffs, backlinks, recent changes, link graph and full-text search.
- A browser editor with live preview, a JSON API, and an optional MCP server for AI agents.

## Run

Requires Python 3.13 or later.

```bash
pip install moziwiki
WIKI_ROOT=./my-wiki python -m uvicorn moziwiki.main:app
# http://localhost:8000
```

To serve a GitHub Wiki, clone it and point `WIKI_ROOT` at the clone. Each save, move, delete or upload becomes one local commit; pulling and pushing are up to you.

```bash
git clone https://github.com/OWNER/REPO.wiki.git
WIKI_ROOT=./REPO.wiki python -m uvicorn moziwiki.main:app
```

To copy a git wiki, history included, into a folder of plain RCS files (`RCS/<page>.md,v`), which `rlog`, `rcsdiff` and `co` understand:

```bash
python -m moziwiki.export_rcs ./REPO.wiki ./wiki-rcs
WIKI_ROOT=./wiki-rcs python -m uvicorn moziwiki.main:app
```

**There is no login.** Anyone who can reach the server can read and edit every page, so keep it on localhost or behind a proxy that authenticates. Run a single worker: page locks are held per process.

## Settings

Settings are environment variables, also read from `.env` in the working directory.

| Variable | Default | Meaning |
|---|---|---|
| `WIKI_ROOT` | `./wiki_data` | Folder that holds the pages |
| `WIKI_ENGINE` | `auto` | What keeps history: `srcs` (SimpleRCS), `git`, `rcs` (the GNU RCS commands), `rcslite` (the same files, in Python), or `auto` (whichever the folder already has, else `srcs`) |
| `WIKI_RCS_DIR` | `RCS` | Name of the folder that holds RCS files, beside the pages |
| `WIKI_DEFAULT_AUTHOR` | `anonymous` | Author of an edit saved without a name; `Name <mail>` is accepted |
| `WIKI_ALLOW_UPLOAD` | `true` | Whether attachments can be uploaded |
| `WIKI_MCP_TOKEN` | unset | Mounts the MCP server at `/mcp` when set |

[All settings](https://github.com/FutureworkLabCorp/moziwiki/blob/main/.env.example)

## License

Apache-2.0. The package bundles Cytoscape.js and Mermaid, both MIT.
