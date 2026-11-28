import pytest

from modules.video_downloader import VideoDownloader
from modules.weather import parse_coordinates


@pytest.mark.parametrize(
    "text,expected",
    [
        ("51.7807506,56.3526702", (51.7807506, 56.3526702)),
        ("51.7, 56.3", (51.7, 56.3)),
        ("-33.9 18.4", (-33.9, 18.4)),
        ("Kyiv", None),
        ("200,10", None),
        ("", None),
    ],
)
def test_parse_coordinates(text, expected):
    assert parse_coordinates(text) == expected


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://www.tiktok.com/tiktoklite", True),
        ("https://www.tiktok.com/", True),
        ("https://vm.tiktok.com/ZSsUrmTfH/", False),
        ("https://www.tiktok.com/@user/video/123", False),
        ("https://www.tiktok.com/t/abc", False),
        ("https://youtube.com/shorts/xyz", False),
    ],
)
def test_is_non_content_url(url, expected):
    assert VideoDownloader._is_non_content_url(url) is expected
