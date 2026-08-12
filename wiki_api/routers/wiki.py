"""Wiki-wide JSON endpoints that don't belong under `/pages/{path}`."""

from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, Depends, Query

from wiki_api.dependencies import get_storage
from wiki_api.schemas import ErrorDetail, GraphEdgeRead, GraphRead, PageSummary
from wiki_api.storage.base import WikiStorage

# `responses={422: {"model": ErrorDetail}}` -- same fix and reasoning as
# routers/pages.py's/routers/assets.py's identical router-level override
# (round 23) -- found auditing this in round 24: this router's own
# `GET /recent-changes` route has a real validated query parameter
# (`limit`, below) that can and does trigger a genuine 422 with this
# corrected shape at runtime, but this router never got the fix applied to
# its two siblings. See ErrorDetail's own docstring (schemas.py).
router = APIRouter(tags=["wiki"], responses={422: {"model": ErrorDetail}})


@router.get("/recent-changes")
def recent_changes(
    storage: Annotated[WikiStorage, Depends(get_storage)],
    # ge=1: mirrors routers/pages.py's get_history `limit` param -- see that
    # route's comment for why a bare `int | None` is wrong here too.
    # get_recent_changes() -> LocalFileStorage.get_recent_changes() does
    # `changes[:limit]`, plain Python slice semantics: limit=0 silently
    # means "empty list" (not "unlimited", which `[:0]` doesn't spell) and a
    # negative limit silently means "all but the last |limit| entries"
    # (`[:-1]` drops the oldest) -- neither is a value a caller could
    # sensibly mean, so reject them with a normal 422 instead of passing
    # them through (found auditing this: the sibling /history endpoint was
    # already fixed for the exact same class of surprise, this one wasn't).
    #
    # `int`, not `int | None` -- found auditing this in round 44. Unlike
    # `/pages/{path}/history`'s OWN `limit` (default `None`, where
    # omitting the query param genuinely reaches `None` -- see that
    # route's own comment -- and the storage layer treats `None` as a
    # real, meaningful "unlimited" value), THIS endpoint's own default is
    # `50`, not `None` -- there is no way for a client to ever actually
    # reach `None` here (omitting the param uses the `50` default;
    # explicitly sending an empty/null value is REJECTED with a 422 by
    # `Query(ge=1)`, confirmed directly: `GET /recent-changes?limit=`
    # returns 422 "unable to parse string as an integer", not a
    # successful request with `limit=None`). The pre-fix `int | None`
    # annotation nonetheless made FastAPI's generated OpenAPI schema
    # declare `limit` as `anyOf: [{type: integer, minimum: 1}, {type:
    # null}]` -- actively WRONG, not just imprecise, about which values
    # are genuinely reachable: a codegen consumer (openapi-generator,
    # orval, etc.) following the spec could reasonably construct a
    # request passing `limit=null` expecting it to succeed (mirroring
    # the sibling /history endpoint's own real, correct nullable
    # behavior) and get an unexpected 422 instead.
    limit: Annotated[int, Query(ge=1)] = 50,
) -> list[PageSummary]:
    """§4.3: `list_pages()` sorted by date — no separate activity log."""
    return [PageSummary(**asdict(page)) for page in storage.get_recent_changes(limit=limit)]


@router.get("/graph")
def link_graph(storage: Annotated[WikiStorage, Depends(get_storage)]) -> GraphRead:
    graph = storage.get_link_graph()
    return GraphRead(
        nodes=graph.nodes,
        unresolved=graph.unresolved,
        edges=[GraphEdgeRead(**asdict(edge)) for edge in graph.edges],
        page_tags=graph.page_tags,
    )
