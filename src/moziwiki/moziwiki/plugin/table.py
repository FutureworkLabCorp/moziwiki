"""```table: comma-separated lines as a table, the first one its headings."""

import csv

from markupsafe import Markup


def _row(tag, cells):
    return Markup("<tr>\n{}</tr>\n").format(
        Markup("").join(Markup("  <{0}>{1}</{0}>\n").format(tag, cell.strip()) for cell in cells)
    )


def processor(wiki, text):
    head, *rows = csv.reader(text.strip().splitlines(), skipinitialspace=True)
    return Markup("<table>\n<thead>\n{}</thead>\n<tbody>\n{}</tbody>\n</table>\n").format(
        _row("th", head), Markup("").join(_row("td", row) for row in rows if row)
    )
