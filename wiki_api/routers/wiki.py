"""Wiki-wide JSON endpoints that don't belong under `/pages/{path}`."""

from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, Depends

from wiki_api.dependencies import get_storage
from wiki_api.schemas import PageSummary
from wiki_api.storage.base import WikiStorage

router = APIRouter(tags=["wiki"])


@router.get("/recent-changes")
def recent_changes(
    storage: Annotated[WikiStorage, Depends(get_storage)],
    limit: int | None = 50,
) -> list[PageSummary]:
    """§4.3: `list_pages()` sorted by date — no separate activity log."""
    return [PageSummary(**asdict(page)) for page in storage.get_recent_changes(limit=limit)]
