"""Storage backends for the wiki API.

`base.py` defines the `WikiStorage` contract; `local.py` is the only
implementation for the POC (local filesystem, GPC-186). The PAGE and
VERSION surface is backend-agnostic: satisfy `WikiStorage` and the whole
`/pages` CRUD/history API, search, backlinks, the graph and the MCP page
tools all work unchanged, because they are written against the ABC.

Two things a second backend still has to do, and both are deliberate rather
than oversights (this docstring used to promise the opposite -- found
auditing this in round 47). `dependencies._local_storage` constructs
`LocalFileStorage` by name and there is no backend setting to select
another, so wiring one in means editing that module. And the capabilities
that genuinely need files on a disk -- `list_asset_paths`,
`resolve_readable_path`, `orphaned_assets`, `external_changes`,
`list_history_paths`, `check_usable` -- live on `LocalFileStorage` rather
than on the ABC, precisely so a backend with no filesystem is not forced to
invent answers for them (see `base.py`'s own reasoning on
`orphaned_assets()`); their consumers `isinstance`-check and return 501, or
degrade, instead. `GET /assets/*`, `GET /external-changes` and
`GET /orphan-assets` 501 until a new backend is given its own answer for
them, and `![[image.png]]` renders as a literal path rather than an
`<img>` (`routers/views.py`'s embed resolution degrades rather than
failing the page).
"""
