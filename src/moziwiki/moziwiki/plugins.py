"""Plugins, the way MoniWiki has them: one file per plugin, found by its name.

`plugin/PageCount.py` answers `<<PageCount(...)>>` when it defines `macro`, and a
```PageCount fence when it defines `processor`. A theme's template calls the first
as `{{ macro("PageCount", "...") }}` (`templating.py`). One that defines `action`
answers `/wiki/<page>?action=PageCount`. Names ignore case. A file of the
same name in `WIKI_PLUGIN_DIR` replaces the one that comes with the wiki.

They get a `Wiki` and the text they were called with, or the address's
parameters for an `action`, and return Markdown, or HTML wrapped in `markupsafe.Markup`. In that Markdown other macros
stay text and `![[Page]]` shows a link. An `action` may also return a
`fastapi.Response`, which is sent as it is. It must only read: a link, or a
search engine that follows one, is enough to run it.
"""

import importlib.util
import logging
import re
import sys
import unicodedata
from collections.abc import Callable
from functools import cached_property, lru_cache
from pathlib import Path
from types import ModuleType

from markupsafe import Markup

from moziwiki.markup import page_name, page_url
from moziwiki.storage.base import PageInfo, WikiStorage

logger = logging.getLogger(__name__)

_BUILTIN = Path(__file__).parent / "plugin"
#: Plugin calls one render makes. Each may list the whole wiki, and anyone who
#: can save a page can write any number of them.
_MAX_CALLS = 100
_NOT_INLINE_RE = re.compile(r"<(?:p|ul|ol|dl|div|table|h[1-6]|hr|pre|blockquote|section|nav|details)\b")


def fold(name: str) -> str:
    """For comparing names. macOS writes Hangul file names decomposed, and people type them composed."""
    return unicodedata.normalize("NFC", name).casefold()


class Wiki:
    """What a plugin is handed. Made for one render of one page, so what it
    has read once is not read again."""

    def __init__(self, storage: WikiStorage, path: str, plugins: dict[str, ModuleType], site: str = "") -> None:
        self.storage = storage
        #: The page being shown, also inside one it embeds. Empty for an unsaved one.
        self.path = path
        #: The wiki's own address, `https://wiki.example/`, for links that are
        #: read elsewhere. Only an action has it.
        self.site = site
        self._plugins = plugins
        self._calls_left = _MAX_CALLS

    @cached_property
    def pages(self) -> list[str]:
        """Every page's path."""
        return self.storage.list_page_paths()

    @cached_property
    def changes(self) -> list[PageInfo]:
        """Every page with its last change, the newest first."""
        return self.storage.get_recent_changes()

    @cached_property
    def alias_index(self) -> Callable[[], dict[str, list[str]]]:
        """For links by a page's alias. Reads every page once a link needs it."""
        return self.storage.alias_index()

    def link(self, path: str) -> Markup:
        return Markup('<a class="wikilink" href="{}">{}</a>').format(page_url(path), page_name(path))

    def find(self, name: str, kind: str) -> Callable | None:
        return getattr(self._plugins.get(fold(name)), kind, None)

    def run(self, name: str, kind: str, text: str, render: Callable[[str], str], *, inline: bool = False) -> str:
        """The HTML of a plugin's answer. One that fails says so in its place,
        above the text of its fence, and leaves the rest of the page alone."""
        source = str(Markup("<pre><code>{}</code></pre>\n").format(text)) if kind == "processor" else ""
        if self._calls_left <= 0:
            return _notice(f"{name}: this page calls more than {_MAX_CALLS} plugins", inline) + source
        self._calls_left -= 1
        try:
            answer = getattr(self._plugins[fold(name)], kind)(self, text)
            html = str(answer) if isinstance(answer, Markup) else render(str(answer))
        except Exception:
            logger.exception("plugin %s failed on %r", name, self.path)
            return _notice(f"{name}: this plugin failed; the server's log says why", inline) + source
        if not inline:
            return html
        html = unwrap(html)
        if _NOT_INLINE_RE.search(html):
            return _notice(f"{name}: put this macro in a paragraph of its own", inline)
        return html


def unwrap(html: str) -> str:
    """What is in the `<p>`, when `html` is one paragraph and nothing else."""
    text = html.rstrip()
    alone = text.startswith("<p>") and text.endswith("</p>") and text.count("</p>") == 1
    return text[3:-4] if alone else html


def _notice(message: str, inline: bool) -> str:
    html = Markup('<span class="wiki-embed-missing">{}</span>').format(message)
    return str(html) if inline else f"<p>{html}</p>\n"


@lru_cache
def load(site_dir: Path | None = None) -> dict[str, ModuleType]:
    """Every plugin by its folded name. Read once: a change needs a restart."""
    found = {}
    for folder in (_BUILTIN, site_dir):
        for file in sorted(folder.glob("[!_.]*.py")) if folder else ():
            spec = importlib.util.spec_from_file_location(f"moziwiki_plugin_{file.stem}", file)
            if spec is None or spec.loader is None:  # never so for a `.py` file
                continue
            module = importlib.util.module_from_spec(spec)
            # Before it runs: `dataclasses` looks its module up here.
            sys.modules[spec.name] = module
            try:
                spec.loader.exec_module(module)
            except Exception:
                logger.exception("plugin %s could not be loaded", file)
                continue
            found[fold(file.stem)] = module
    return found
