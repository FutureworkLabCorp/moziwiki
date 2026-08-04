"""Wiki-wide JSON endpoints that don't belong under `/pages/{path}`."""

from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, Depends

from wiki_api.dependencies import get_storage
from wiki_api.schemas import GraphEdgeRead, GraphRead, PageSummary
from wiki_api.storage.base import WikiStorage

router = APIRouter(tags=["wiki"])


@router.get("/recent-changes")
def recent_changes(
    storage: Annotated[WikiStorage, Depends(get_storage)],
    limit: int | None = 50,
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
    )
