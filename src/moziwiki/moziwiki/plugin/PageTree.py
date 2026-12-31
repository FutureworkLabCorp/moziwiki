"""<<PageTree()>>: every page under its folder, with the one being shown marked. The left column of every screen."""

import unicodedata

from markupsafe import Markup

from moziwiki.markup import page_name, page_url
from moziwiki.storage.exceptions import StorageAccessError, StorageMisconfiguredError


def _shown(wiki):
    """The listed path of the page being shown. The address may compose its Hangul or accents otherwise."""
    if wiki.path in wiki.pages:
        return wiki.path
    name = unicodedata.normalize("NFC", wiki.path)
    return next((path for path in wiki.pages if unicodedata.normalize("NFC", path) == name), None)


def _folder(node, shown, prefix=""):
    # `open`, so that every page is there without a script; sidebar.js closes
    # what the reader closed before, and knows a folder by `data-folder`.
    rows = []
    for name in sorted(filter(None, node), key=str.lower):
        inside = _folder(node[name], shown, f"{prefix}{name}/")
        row = Markup('<li><details open data-folder="{}"><summary>{}</summary>{}</details></li>')
        rows.append(row.format(prefix + name, name, inside))
    for path in sorted(node[""], key=str.lower):
        here = Markup(' class="active" aria-current="page"') if path == shown else ""
        row = Markup('<li><a{} href="{}">{}</a></li>')
        rows.append(row.format(here, page_url(path), page_name(path).rsplit("/", 1)[-1]))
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
    tree = {"": []}  # "" holds a folder's own pages: no folder can have that name
    for path in pages:
        *folders, _ = path.split("/")
        node = tree
        for folder in folders:
            node = node.setdefault(folder, {"": []})
        node[""].append(path)
    return title(f"Pages ({len(pages)})") + _folder(tree, _shown(wiki))
