"""Frame of an uploaded video used for an entity thumbnail."""

import io
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
from PIL import Image, ImageStat

from .conftest import TempProject

pytestmark = pytest.mark.skipif(
    not shutil.which("ffmpeg"), reason="ffmpeg is not available"
)


def make_video(path: Path) -> bytes:
    """Encode a clip getting brighter from black (first) to white (last frame)"""
    subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=96x54:r=25:d=4,geq=lum='N*255/99':cb=128:cr=128",
            "-frames:v",
            "100",
            "-c:v",
            "mpeg4",
            "-q:v",
            "2",
            str(path),
        ],
        check=True,
    )
    return path.read_bytes()


def upload(project: TempProject, video: bytes) -> tuple[str, str, str]:
    """Upload the video to a new version, return the version, file, and folder IDs."""
    folder_id = project.create(
        "folder",
        name=f"folder_{uuid.uuid4().hex[:8]}",
        folderType=project.folder_types[0],
    )
    product_id = project.create(
        "product",
        name=f"product_{uuid.uuid4().hex[:8]}",
        folderId=folder_id,
        productType="review",
    )
    version_id = project.create("version", productId=product_id, version=1)
    response = project.api.post(
        f"/api/projects/{project.name}/versions/{version_id}/reviewables",
        content=video,
        headers={"x-file-name": "review.mp4", "content-type": "video/mp4"},
    )
    assert response.status_code == 200, response.text
    return version_id, response.json()["fileId"], folder_id


def thumbnail_brightness(project: TempProject, version_id: str) -> float:
    response = project.api.get(
        f"/api/projects/{project.name}/versions/{version_id}/thumbnail"
    )
    assert response.status_code == 200, response.text
    image = Image.open(io.BytesIO(response.content)).convert("L")
    return ImageStat.Stat(image).mean[0]


def test_thumbnail_frame_from_anatomy(temp_project: TempProject, tmp_path: Path):
    project = temp_project
    video = make_video(tmp_path / "review.mp4")

    anatomy_url = f"/api/projects/{project.name}/anatomy"
    anatomy = project.api.get(anatomy_url).json()
    anatomy["reviewables"]["thumbnail_frame_position"] = 1.0
    assert project.api.post(anatomy_url, json=anatomy).status_code == 204

    default_version, _, _ = upload(project, video)

    assert thumbnail_brightness(project, default_version) > 220


def test_thumbnail_from_player_frame(temp_project: TempProject, tmp_path: Path):
    project = temp_project
    version_id, file_id, folder_id = upload(
        project, make_video(tmp_path / "review.mp4")
    )
    url = f"/api/projects/{project.name}/versions/{version_id}/thumbnail/fromFile"

    response = project.api.post(url, json={"fileId": file_id, "timestamp": 3.9})
    assert response.status_code == 200, response.text
    assert thumbnail_brightness(project, version_id) > 220

    # A player paused at the end reports the full duration: the last frame is used
    project.api.post(url, json={"fileId": file_id, "timestamp": 0.0})
    response = project.api.post(url, json={"fileId": file_id, "timestamp": 4.0})
    assert response.status_code == 200, response.text
    assert thumbnail_brightness(project, version_id) > 220

    response = project.api.post(url, json={"fileId": "0" * 32, "timestamp": 1.0})
    assert response.status_code == 404

    bad_id = "/./././././././././././etc/hosts"
    response = project.api.post(url, json={"fileId": bad_id, "timestamp": 1.0})
    assert response.status_code == 400  # Ayon returns 400 for validation errors

    folder_url = f"/api/projects/{project.name}/folders/{folder_id}/thumbnail/fromFile"
    response = project.api.post(folder_url, json={"fileId": file_id, "timestamp": 3.9})
    assert response.status_code == 200, response.text
