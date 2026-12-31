"""?action=Rss: the 20 pages changed last, as a feed. It is the same one whatever page it is asked of."""

import re
from datetime import datetime
from email.utils import format_datetime

from fastapi import Response
from markupsafe import Markup, escape

from moziwiki.markup import page_name, page_url

_NOT_XML_RE = re.compile("[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def action(wiki, params):
    site = wiki.site.rstrip("/")
    items = Markup(
        ""
    ).join(
        Markup(
            '<item><title>{}</title><link>{}</link><guid isPermaLink="false">{}</guid>'
            "<pubDate>{}</pubDate><description>{}</description></item>\n"
        ).format(
            page_name(page.path),
            site + page_url(page.path),
            f"{page.path}@{page.version}",
            format_datetime(datetime.fromisoformat(page.date).astimezone()),
            str(escape(f"{page.author}: {page.message}")),  # a reader takes a description for HTML
        )
        for page in wiki.changes[:20]
        if page.date  # a page nobody saved through the wiki has none
    )
    feed = Markup(
        '<?xml version="1.0" encoding="utf-8"?>\n<rss version="2.0"><channel><title>Recent changes</title>'
        "<link>{}</link><description>The pages changed last</description>\n{}</channel></rss>\n"
    ).format(f"{site}/recent-changes-page", items)
    return Response(_NOT_XML_RE.sub("", feed), media_type="application/rss+xml")
