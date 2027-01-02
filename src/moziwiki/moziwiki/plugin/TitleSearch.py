"""<<TitleSearch(plan)>>: the pages with these words in their name.

?action=TitleSearch&value=plan lists them too, or opens the page when it is the
only one. With &q= instead it answers names and addresses as JSON, which the
header's search suggests while one types (`templates/js/title_search.js`).
"""

from fastapi.responses import JSONResponse, RedirectResponse
from markupsafe import Markup

from moziwiki.markup import page_name, page_url
from moziwiki.storage.base import SearchHit
from moziwiki.templating import html_response
from moziwiki.titles import find

_MOST = 100


def macro(wiki, args):
    links = Markup("").join(Markup("<li>{}</li>\n").format(wiki.link(path)) for path in find(wiki.pages, args, _MOST))
    return Markup("<ul>\n{}</ul>\n").format(links) if links else "No such pages."


def action(wiki, params):
    if "q" in params:
        return JSONResponse(
            [{"name": page_name(path), "url": page_url(path)} for path in find(wiki.pages, params["q"], 20)]
        )
    query = params.get("value", "")
    found = find(wiki.pages, query, _MOST)
    if len(found) == 1:
        return RedirectResponse(page_url(found[0]), 307)
    return html_response(
        "search.html",
        title=f"Search: {query}" if query else "Search",
        query=query,
        text=False,
        hits=[SearchHit(path, ()) for path in found],
        truncated=len(found) >= _MOST,
        wiki=wiki,
    )
