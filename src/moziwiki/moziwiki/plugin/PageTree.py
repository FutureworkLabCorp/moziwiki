"""<<PageTree()>>: every page under its folder, with the one being shown marked.

<<PageTree(20)>> is folded, and stops after 20 pages. The right column of every screen has that one.
"""

import unicodedata

from markupsafe import Markup

from moziwiki.markup import front_pages, page_name, page_url
from moziwiki.storage.exceptions import StorageAccessError, StorageMisconfiguredError


def _shown(wiki):
    """The listed path of the page being shown. The address may compose its Hangul or accents otherwise."""
    if wiki.path in wiki.pages:
        return wiki.path
    name = unicodedata.normalize("NFC", wiki.path)
    return next((path for path in wiki.pages if unicodedata.normalize("NFC", path) == name), None)


def _page(path, shown, kind=""):
    here = Markup(' class="active" aria-current="page"') if path == shown else ""
    row = Markup('<li{}><a{} href="{}">{}</a></li>')
    return row.format(kind, here, page_url(path), page_name(path).rsplit("/", 1)[-1])


def _folder(node, shown, prefix=""):
    # `open`, so that every page is there without a script; sidebar.js closes
    # what the reader closed before, and knows a folder by `data-folder`.
    rows = []
    for name in sorted(filter(None, node), key=str.lower):
        inside = _list(_folder(node[name], shown, f"{prefix}{name}/"))
        row = Markup('<li><details open data-folder="{}"><summary>{}</summary>{}</details></li>')
        rows.append(row.format(prefix + name, name, inside))
    rows += [_page(path, shown) for path in sorted(node[""], key=str.lower)]
    return rows


def _order(path):
    """Sorts as `_folder()` shows: at each level the folders, then the pages."""
    *folders, page = path.lower().split("/")
    return [*((0, name) for name in folders), (1, page)]


def _list(rows):
    return Markup('<ul class="sidebar-tree">{}</ul>').format(Markup("").join(rows))


def macro(wiki, args):
    title = Markup('<div class="sidebar-section-label">{}</div>').format
    note = Markup('<p class="empty-state">{}</p>').format
    try:
        pages = wiki.pages
    except (StorageMisconfiguredError, StorageAccessError):
        # One folder nobody may read is enough for this, and the screen around it still works.
        return title("Pages") + note("Unable to load the page list.")
    if not pages:
        return title("Pages") + note("No pages yet.")
    front = front_pages(pages)
    rest = sorted((path for path in pages if path not in front), key=_order)
    most = int(args) if args.strip() else len(pages)
    tree = {"": []}  # "" holds a folder's own pages: no folder can have that name
    for path in rest[: max(most - len(front), 0)]:
        *folders, _ = path.split("/")
        node = tree
        for folder in folders:
            node = node.setdefault(folder, {"": []})
        node[""].append(path)
    shown = _shown(wiki)
    # wiki.css keeps the first one in sight when the list scrolls.
    rows = [_page(path, shown, "" if i else Markup(' class="front"')) for i, path in enumerate(front)]
    rows += _folder(tree, shown)
    # Without its script the box would do nothing: find_page.js shows it.
    find = Markup(
        '<input type="search" class="sidebar-find" placeholder="Find a page or section…"'
        ' aria-label="Find a page or section" autocomplete="off" hidden>'
    )
    more = Markup('<a class="sidebar-more" href="/all-pages">All {} pages</a>').format(len(pages))
    return Markup('{}<details class="sidebar-pages"{}><summary>Pages ({})</summary>{}{}</details>').format(
        find, "" if args.strip() else Markup(" open"), len(pages), _list(rows), more if most < len(pages) else ""
    )
