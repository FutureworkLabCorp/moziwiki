"""<<PageList(Plan)>>: the pages with this in their name, or every page."""

from markupsafe import Markup

from moziwiki.markup import page_name


def macro(wiki, args):
    needle = args.strip().casefold()
    pages = [path for path in wiki.pages if needle in page_name(path).casefold()]
    if not pages:
        return "No such pages."
    return Markup("<ul>\n{}</ul>\n").format(
        Markup("").join(Markup("<li>{}</li>\n").format(wiki.link(p)) for p in pages)
    )
