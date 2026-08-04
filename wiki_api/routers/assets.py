"""`/assets/{path}` — read-only static file serving for wiki-embedded images.

No upload endpoint exists for the POC: place image files directly under
`WIKI_ROOT` the same way you'd add them via Finder/Explorer/Dropbox — the
same "it's a real file on disk" philosophy pages themselves follow (see
docs/POC_SPEC.md's guiding principles). A future upload endpoint can reuse
`LocalFileStorage.resolve_readable_path()`'s validation.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse

from wiki_api.dependencies import get_storage
from wiki_api.storage.base import WikiStorage
from wiki_api.storage.local import LocalFileStorage

router = APIRouter(tags=["assets"])


@router.get("/assets/{path:path}")
def get_asset(path: str, storage: Annotated[WikiStorage, Depends(get_storage)]) -> FileResponse:
    if not isinstance(storage, LocalFileStorage):
        # Defensive, not just decorative: guards against a future non-local
        # WikiStorage implementation reaching this route without anyone
        # having updated it — see the module docstring.
        raise HTTPException(status_code=501, detail="Asset serving isn't supported by the active storage backend")

    # resolve_readable_path() can raise InvalidPagePathError; that's caught
    # by the app-wide handler registered in wiki_api/errors.py (-> 400), the
    # same as every other path-validation error in this API.
    file_path = storage.resolve_readable_path(path)
    if not file_path.is_file():
        raise HTTPException(status_code=404, detail=f"Asset not found: {path!r}")
    return FileResponse(file_path)
