"""<<LikePages(Plan-B)>>: the pages whose name starts or ends with the same word. ?action=LikePages: for this page."""

import re
import unicodedata

from markupsafe import Markup

from moziwiki.markup import page_name
from moziwiki.plugins import fold


def _words(name):
    """Plan-B, Plan_B and PlanB all are Plan, B. A folder is not part of a name."""
    name = unicodedata.normalize("NFC", name.rsplit("/", 1)[-1])
    return [word for word in re.split(r"[\W_]+|(?<=[a-z0-9])(?=[A-Z])", name) if word]


def macro(wiki, args):
    words = _words(args.strip() or page_name(wiki.path))
    if not words:
        return "No such pages."
    others = [(path, _words(page_name(path))) for path in wiki.pages if path != wiki.path]
    out = Markup("")
    for label, end in ((f"{words[0]}…", 0), (f"…{words[-1]}", -1)):
        alike = [path for path, name in others if name and fold(name[end]) == fold(words[end])]
        if alike:
            links = Markup("").join(Markup("<li>{}</li>\n").format(wiki.link(path)) for path in alike)
            out += Markup("<p><strong>{}</strong></p>\n<ul>\n{}</ul>\n").format(label, links)
    return out or "No such pages."


def action(wiki, params):
    return macro(wiki, params.get("value", ""))
