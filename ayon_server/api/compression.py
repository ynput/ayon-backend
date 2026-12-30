__all__ = ["compress_file"]

import gzip
import os
from functools import lru_cache

from fastapi.responses import FileResponse, Response
from starlette.datastructures import Headers

# Text formats only: images, videos, fonts and archives are compressed already
COMPRESSED_EXTENSIONS = {".css", ".html", ".js", ".json", ".map", ".mjs", ".svg"}

# Tiny files don't get smaller, huge ones would take too much time and memory
MIN_SIZE = 1024
MAX_SIZE = 10 * 1024 * 1024


@lru_cache(maxsize=512)
def _read_compressed(path: str, mtime_ns: int, size: int) -> bytes:
    # mtime and size are only a part of the cache key:
    # a file that changes (e.g. an addon in development) is compressed again
    with open(path, "rb") as file:
        return gzip.compress(file.read(), compresslevel=6, mtime=0)


def compress_file(response: FileResponse, request_headers: Headers) -> Response:
    """Return a gzipped version of a static file response.

    Returns the original response when the client doesn't accept gzip,
    or when the file is not worth compressing. Compressed files are kept
    in memory, so each one is compressed once per worker.

    This function reads the file and blocks: call it from a thread.
    """
    path = os.fspath(response.path)
    if os.path.splitext(path)[1].lower() not in COMPRESSED_EXTENSIONS:
        return response

    stat = os.stat(path)
    if not MIN_SIZE <= stat.st_size <= MAX_SIZE:
        return response

    # Caches must not give the compressed file to clients that can't read it
    response.headers.add_vary_header("Accept-Encoding")

    # Byte ranges refer to the original file
    if "range" in request_headers:
        return response
    if "gzip" not in request_headers.get("accept-encoding", ""):
        return response

    content = _read_compressed(path, stat.st_mtime_ns, stat.st_size)
    # Content-Length, Last-Modified and ETag, as FileResponse sends them
    response.set_stat_headers(stat)
    headers = dict(response.headers)
    headers["content-encoding"] = "gzip"
    headers["content-length"] = str(len(content))
    headers.pop("accept-ranges", None)
    if etag := headers.get("etag"):
        # Weak: same file, but not the same bytes
        headers["etag"] = f"W/{etag}"
    return Response(content, status_code=response.status_code, headers=headers)
