"""<<PageList(Plan)>>: the pages with this in their name, or every page."""

from markupsafe import Markup

from moziwiki.markup import page_name
from moziwiki.plugins import fold


def macro(wiki, args):
    needle = fold(args.strip())
    pages = [path for path in wiki.pages if needle in fold(page_name(path))]
    if not pages:
        return "No such pages."
    return Markup("<ul>\n{}</ul>\n").format(
        Markup("").join(Markup("<li>{}</li>\n").format(wiki.link(p)) for p in pages)
    )
