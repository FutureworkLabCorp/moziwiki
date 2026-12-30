"""<<RecentChanges(10)>>: the pages changed last, by day. 20 without a number."""

from itertools import groupby

from markupsafe import Markup


def macro(wiki, args):
    changes = wiki.changes[: int(args) if args.strip() else 20]
    out = Markup("")
    for day, pages in groupby(changes, key=lambda page: page.date[:10]):
        out += Markup("<p><strong>{}</strong></p>\n<ul>\n").format(day or "No history yet")
        for page in pages:
            out += Markup("<li>{} {} {} {}</li>\n").format(
                page.date[11:16], wiki.link(page.path), page.author, page.message.partition("\n")[0]
            )
        out += Markup("</ul>\n")
    return out or "Nothing yet."
