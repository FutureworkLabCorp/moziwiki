"""The `moziwiki` command, also `python -m moziwiki`: serves one folder of pages."""

import argparse
import os
from collections.abc import Sequence

import uvicorn

from moziwiki import __version__


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="moziwiki",
        description="Serve a folder of Markdown files as a wiki.",
        epilog="There is no login: anyone who can reach HOST can read and edit every page. "
        "Other settings are WIKI_* environment variables, also read from .env.",
    )
    parser.add_argument("root", nargs="?", help="folder that holds the pages (default: WIKI_ROOT, or ./wiki_data)")
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on (default: %(default)s)")
    parser.add_argument("--port", type=int, default=8000, help="port to listen on (default: %(default)s)")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)

    # `is not None`: an empty folder name has to reach `Settings`, which refuses it.
    if args.root is not None:
        os.environ["WIKI_ROOT"] = args.root
    # Page locks are per process, and without `workers` uvicorn takes $WEB_CONCURRENCY.
    # By name, so that the app reads its settings only now, with the folder above.
    uvicorn.run("moziwiki.main:app", host=args.host, port=args.port, workers=1)


if __name__ == "__main__":
    main()
