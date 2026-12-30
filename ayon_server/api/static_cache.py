__all__ = ["get_cache_control", "is_not_modified"]

import re
from collections.abc import Mapping

ONE_YEAR = 365 * 24 * 60 * 60

# A name with a hash of the content, as Vite writes it: assets/index-Bp0aOjm3.js
# The hash has a digit or a capital, so assets/user-settings.js doesn't look like one.
HASHED_FILE = re.compile(
    r"(^|/)assets/(.*/)?[^/]*-(?=[\w-]*[A-Z0-9][\w-]*\.)[\w-]{8}\.\w+$"
)


def get_cache_control(path: str) -> str | None:
    """Return the Cache-Control header of a file of the web app or an addon's frontend

    The browser keeps files with a hash in their name: they never change. Files that
    refer to those are checked every time. The rest is up to the browser.
    """
    if HASHED_FILE.search(path):
        return f"public, max-age={ONE_YEAR}, immutable"
    if path.endswith((".html", "remoteEntry.js")):
        return "no-cache"
    return None


def is_not_modified(etag: str, request_headers: Mapping[str, str]) -> bool:
    """Return True when the client has this version of a file already"""
    known = request_headers.get("if-none-match", "").split(",")
    # W/: the client has the compressed file
    return etag in [tag.strip().removeprefix("W/") for tag in known]
