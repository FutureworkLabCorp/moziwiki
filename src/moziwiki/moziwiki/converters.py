"""Shared Starlette path converters, registered once at import time.

Split out from routers/pages.py (which needs this) so routers/views.py can
`import` it directly instead of depending on pages.py having been imported
first for the registration side-effect to have already run — convertor
registration (`register_url_convertor`) is a process-global dict write, and
route regex compilation reads it eagerly at route-decoration time (not
lazily at request time), so import order would otherwise matter. Both
routers importing this module directly removes that fragile coupling;
Python's module cache makes the registration run exactly once either way.
"""

from starlette.convertors import StringConvertor, register_url_convertor


class VersionConvertor(StringConvertor):
    """Restricts a `{version}` path segment to SimpleRCS's `N.N` format or a
    git commit hash (`GitFileStorage`).

    SimpleRCS version strings are always `int.int` (see `SimpleRCS.commit()`'s
    version-increment logic — it only ever bumps the last `.`-separated
    component), so this can never accidentally match a real page path, which
    always ends in `.md`. Used wherever a route has a `{version}` segment
    followed by nothing else — see routers/pages.py and routers/views.py for
    why that's a routing-correctness requirement, not just a nicety.
    """

    regex = r"(?:\d+\.\d+|[0-9a-f]{7,40})"


register_url_convertor("version", VersionConvertor())
