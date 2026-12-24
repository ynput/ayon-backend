"""JS, CSS and other text files are gzipped for clients that accept it."""

import gzip
import os
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from ayon_server.api import compression, frontend
from ayon_server.api.static import serve_static_file
from ayon_server.config import ayonconfig

SCRIPT = "console.log('hello');\n" * 500


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "index.html").write_text("<html>spa</html>")
    (tmp_path / "app.js").write_text(SCRIPT)
    (tmp_path / "remoteEntry.js").write_text(SCRIPT)
    (tmp_path / "small.js").write_text("app")
    (tmp_path / "image.png").write_bytes(b"0" * 5000)
    return tmp_path


@pytest.fixture
def client(root: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(ayonconfig, "frontend_dir", str(root))
    frontend.read_index.cache_clear()
    compression._read_compressed.cache_clear()

    app = FastAPI()

    @app.get("/addons/{path:path}")
    def addon_file(request: Request, path: str):
        return serve_static_file(str(root), path, request)

    frontend.init_frontend(app)
    with TestClient(app) as client:
        yield client
    frontend.read_index.cache_clear()


def get(client: TestClient, path: str, encoding: str = "gzip", **headers: str):
    headers = {key.replace("_", "-"): value for key, value in headers.items()}
    return client.get(path, headers={"Accept-Encoding": encoding, **headers})


def raw_body(client: TestClient, path: str) -> bytes:
    with client.stream("GET", path, headers={"Accept-Encoding": "gzip"}) as res:
        return b"".join(res.iter_raw())


# the web app's own files, and the files of an addon
@pytest.mark.parametrize("prefix", ["", "/addons"])
class TestBothRoutes:
    def test_gzipped_when_accepted(self, client: TestClient, prefix: str) -> None:
        path = f"{prefix}/app.js"
        res = get(client, path, "gzip, deflate, br")
        assert res.status_code == 200 and res.text == SCRIPT
        assert res.headers["content-encoding"] == "gzip"
        assert res.headers["vary"] == "Accept-Encoding"
        assert "javascript" in res.headers["content-type"]

        body = raw_body(client, path)
        assert gzip.decompress(body).decode() == SCRIPT
        assert int(res.headers["content-length"]) == len(body) < len(SCRIPT)

    def test_plain_when_not_accepted(self, client: TestClient, prefix: str) -> None:
        res = get(client, f"{prefix}/app.js", "identity")
        assert res.text == SCRIPT
        assert "content-encoding" not in res.headers
        assert res.headers["vary"] == "Accept-Encoding"

    def test_same_validators(self, client: TestClient, prefix: str) -> None:
        # browsers decide how long they keep a file by its Last-Modified header
        plain = get(client, f"{prefix}/app.js", "identity").headers
        gzipped = get(client, f"{prefix}/app.js").headers
        assert gzipped["last-modified"] == plain["last-modified"]
        assert gzipped["etag"] == f"W/{plain['etag']}"

    def test_other_files_stay_as_they_are(
        self, client: TestClient, prefix: str
    ) -> None:
        for name in ("image.png", "small.js"):
            res = get(client, f"{prefix}/{name}")
            assert res.status_code == 200
            assert "content-encoding" not in res.headers, name

    def test_range_of_the_original_file(self, client: TestClient, prefix: str) -> None:
        res = get(client, f"{prefix}/app.js", Range="bytes=0-10")
        assert res.status_code == 206 and res.text == SCRIPT[:11]
        assert "content-encoding" not in res.headers

    def test_changed_file(self, client: TestClient, root: Path, prefix: str) -> None:
        assert get(client, f"{prefix}/app.js").text == SCRIPT
        changed = SCRIPT.replace("hello", "world")  # same size
        (root / "app.js").write_text(changed)
        os.utime(root / "app.js", (1, 1))
        assert get(client, f"{prefix}/app.js").text == changed


def not_modified(res: httpx.Response) -> bool:
    return res.status_code == 304 and not res.content


def test_revalidation(client: TestClient) -> None:
    for encoding in ("gzip", "identity"):
        etag = get(client, "/app.js", encoding).headers["etag"]
        assert not_modified(get(client, "/app.js", encoding, If_None_Match=etag))
    assert get(client, "/app.js", If_None_Match='W/"other"').status_code == 200


def test_remote_entry_is_still_not_cached(client: TestClient) -> None:
    res = get(client, "/remoteEntry.js")
    assert res.headers["content-encoding"] == "gzip"
    assert res.headers["cache-control"] == "no-cache"


def test_compressed_once(client: TestClient) -> None:
    for _ in range(3):
        get(client, "/app.js")
    info = compression._read_compressed.cache_info()
    assert (info.misses, info.hits) == (1, 2)
