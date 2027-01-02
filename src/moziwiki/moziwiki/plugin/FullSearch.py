"""?action=FullSearch&value=plan: the pages with this in their text or name, and the lines it is in.

It reads every page (docs/SPEC.md §3), so it is no macro: a page would do that each time it is shown.
"""

from moziwiki.templating import html_response

_MOST = 100


def action(wiki, params):
    query = params.get("value", "")
    hits = wiki.storage.search(query, limit=_MOST)
    return html_response(
        "search.html",
        title=f"Search: {query}" if query else "Search",
        query=query,
        text=True,
        hits=hits,
        # `search()` stops at the limit, so a full list means that there may be more.
        truncated=len(hits) >= _MOST,
        wiki=wiki,
    )
