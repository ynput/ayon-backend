"""Static files: gzipped for clients that accept it, and kept by browsers."""

import gzip
import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ayon_server.addons.library import AddonLibrary
from ayon_server.api import compression, frontend
from ayon_server.api.static import addon_static_router
from ayon_server.config import ayonconfig

SCRIPT = "console.log('hello');\n" * 500


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "index.html").write_text("<html>spa</html>")
    (tmp_path / "app.js").write_text(SCRIPT)
    (tmp_path / "remoteEntry.js").write_text(SCRIPT)
    (tmp_path / "small.js").write_text("app")
    (tmp_path / "image.png").write_bytes(b"0" * 5000)
    (tmp_path / "assets").mkdir()
    for name in ("app-Bp0a-jm3.js", "user-settings.js"):
        (tmp_path / "assets" / name).write_text(SCRIPT)
    return tmp_path


class Addon:
    def __init__(self, root: Path) -> None:
        self.root = root

    def get_frontend_dir(self) -> str:
        return str(self.root)

    get_public_dir = get_frontend_dir


@pytest.fixture
def client(root: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(ayonconfig, "frontend_dir", str(root))
    frontend.read_index.cache_clear()
    compression._read_compressed.cache_clear()

    monkeypatch.setattr(AddonLibrary, "addon", lambda *_: Addon(root))

    app = FastAPI()
    app.include_router(addon_static_router)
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
@pytest.mark.parametrize("prefix", ["", "/addons/planner/1.0.0/frontend"])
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

    def test_unchanged_file_is_not_sent_again(
        self, client: TestClient, prefix: str
    ) -> None:
        for encoding in ("gzip", "identity"):
            headers = get(client, f"{prefix}/remoteEntry.js", encoding).headers
            res = get(
                client,
                f"{prefix}/remoteEntry.js",
                encoding,
                If_None_Match=f'"other", {headers["etag"]}',
            )
            assert res.status_code == 304 and not res.content
            assert res.headers["cache-control"] == "no-cache"
        res = get(client, f"{prefix}/remoteEntry.js", If_None_Match='W/"other"')
        assert res.status_code == 200 and res.text == SCRIPT

    def test_browsers_keep_files_with_a_hash(
        self, client: TestClient, prefix: str
    ) -> None:
        kept = get(client, f"{prefix}/assets/app-Bp0a-jm3.js")
        assert kept.headers["cache-control"] == "public, max-age=31536000, immutable"
        for name in ("app.js", "assets/user-settings.js"):
            res = get(client, f"{prefix}/{name}")
            assert res.status_code == 200
            assert "cache-control" not in res.headers, name


def test_missing_file_is_not_kept(client: TestClient) -> None:
    # the web app answers with its index.html
    res = get(client, "/assets/gone-Bp0a-jm3.js")
    assert res.text == "<html>spa</html>"
    assert res.headers["cache-control"] == "no-cache"


def test_other_addon_files_have_no_cache_control(client: TestClient) -> None:
    res = get(client, "/addons/planner/1.0.0/public/assets/app-Bp0a-jm3.js")
    assert res.status_code == 200
    assert "cache-control" not in res.headers


def test_compressed_once(client: TestClient) -> None:
    for _ in range(3):
        get(client, "/app.js")
    info = compression._read_compressed.cache_info()
    assert (info.misses, info.hits) == (1, 2)
