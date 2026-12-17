import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from ayon_server.exceptions import NotFoundException
from ayon_server.helpers.preview import (
    create_video_thumbnail,
    get_file_still,
    get_last_frame_time,
    get_thumbnail_timestamp,
)

VIDEO = {"duration": 10.0, "frameRate": 25.0}


class TestGetThumbnailTimestamp:
    @pytest.mark.parametrize(
        "split, expected",
        [(0.5, 5.0), (0.25, 2.5), (1.0, 10.0 - 1 / 25)],
    )
    def test_position(self, split, expected):
        assert get_thumbnail_timestamp(VIDEO, split) == pytest.approx(expected)

    @pytest.mark.parametrize(
        "media_info",
        [
            VIDEO | {"duration": 0.0},  # image
            VIDEO | {"duration": 0.05},  # very short video
            {},  # unknown (no media info)
        ],
    )
    def test_first_frame_without_duration(self, media_info):
        assert get_thumbnail_timestamp(media_info, 0.5) is None

    def test_first_frame_for_zero_split(self):
        assert get_thumbnail_timestamp(VIDEO, 0.0) is None

    def test_unknown_frame_rate(self):
        assert get_thumbnail_timestamp({"duration": 10.0}, 1.0) == pytest.approx(9.9)


@pytest.mark.parametrize(
    "media_info, expected",
    [
        (VIDEO, 10.0 - 1 / 25),
        ({"duration": 10.0}, 9.9),  # unknown frame rate
        ({"duration": 0.08, "frameRate": 25.0}, 0.04),  # two frames
        ({"duration": 0.05}, 0.0),  # very short, unknown frame rate
        ({"duration": 0.0}, None),  # image
        ({}, None),  # no media info
    ],
)
def test_last_frame_time(media_info, expected):
    assert get_last_frame_time(media_info) == pytest.approx(expected)


class TestCreateVideoThumbnail:
    def run(self, timestamp, side_effect):
        mock = AsyncMock(side_effect=side_effect)
        with patch("ayon_server.helpers.preview._extract_video_thumbnail", mock):
            result = asyncio.run(
                create_video_thumbnail("video.mp4", timestamp=timestamp)
            )
        return result, [call.kwargs.get("timestamp") for call in mock.call_args_list]

    def test_uses_timestamp(self):
        result, timestamps = self.run(5.0, [b"frame"])
        assert result == b"frame"
        assert timestamps == [5.0]

    def test_first_frame_without_timestamp(self):
        result, timestamps = self.run(None, [b"first"])
        assert result == b"first"
        assert timestamps == [None]

    @pytest.mark.parametrize("failure", [b"", RuntimeError("ffmpeg failed")])
    def test_falls_back_to_first_frame(self, failure):
        result, timestamps = self.run(5.0, [failure, b"first"])
        assert result == b"first"
        assert timestamps == [5.0, None]


class TestGetFileStill:
    def run(self, side_effect):
        extract = AsyncMock(side_effect=side_effect)
        storage = AsyncMock(storage_type="s3")
        with (
            patch("ayon_server.helpers.preview._extract_video_thumbnail", extract),
            patch(
                "ayon_server.helpers.preview.Postgres.fetchrow",
                AsyncMock(return_value=None),
            ),
            patch(
                "ayon_server.helpers.preview.Storages.project",
                AsyncMock(return_value=storage),
            ),
        ):
            result = asyncio.run(get_file_still("p", "0" * 32, 5.0))
        return result, extract

    def test_returns_frame(self):
        result, extract = self.run([b"frame"])
        assert result == b"frame"
        assert extract.call_args.kwargs["timestamp"] == 5.0

    @pytest.mark.parametrize("failure", [b"", RuntimeError("ffmpeg failed")])
    def test_no_first_frame_fallback(self, failure):
        with pytest.raises(NotFoundException):
            self.run([failure, b"first"])
