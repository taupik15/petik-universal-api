import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import app as petik_app


def _fake_resp(status_code: int, payload: dict):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    return resp


def test_new_platforms_detected_and_registered():
    for svc in ("twitch", "bluesky", "bilibili", "streamable"):
        assert svc in petik_app.ALL_SERVICES

    cases = [
        ("https://clips.twitch.tv/FunClipSlug", "twitch"),
        ("https://www.twitch.tv/videos/123456789", "twitch"),
        ("https://bsky.app/profile/alice.bsky.social/post/3abc", "bluesky"),
        ("https://www.bilibili.com/video/BV1xx411c7mD", "bilibili"),
        ("https://b23.tv/abc123", "bilibili"),
        ("https://streamable.com/abcd12", "streamable"),
        ("https://lnkd.in/e12345", "linkedin"),
    ]
    for url, expected in cases:
        _, platform = petik_app._normalise_and_validate(url)
        assert platform == expected


def test_youtube_innertube_ios_audio_fallback(monkeypatch):
    monkeypatch.setenv("PETIK_TEST_ALLOW_FALLBACK", "1")
    fake_payload = {
        "playabilityStatus": {"status": "OK"},
        "videoDetails": {
            "title": "Test Song",
            "author": "Test Artist",
            "lengthSeconds": "185",
            "thumbnail": {"thumbnails": [{"url": "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg"}]},
        },
        "streamingData": {
            "adaptiveFormats": [
                {
                    "itag": 140,
                    "url": "https://rr1---sn-example.googlevideo.com/videoplayback?itag=140",
                    "mimeType": 'audio/mp4; codecs="mp4a.40.2"',
                    "bitrate": 130000,
                    "contentLength": "3000000",
                }
            ]
        },
    }
    with patch.object(petik_app.httpx, "post", return_value=_fake_resp(200, fake_payload)):
        info = petik_app._try_youtube_innertube_ios_audio("https://youtu.be/dQw4w9WgXcQ")
    assert info is not None
    assert info["id"] == "dQw4w9WgXcQ"
    assert info["title"] == "Test Song"
    assert info["duration"] == 185
    assert info["_petik_youtube_client"] == "innertube_ios_audio"
    assert len(info["formats"]) == 1
    assert info["formats"][0]["ext"] == "m4a"
    assert info["formats"][0]["vcodec"] == "none"


def test_vxtwitter_and_fxtwitter_fallback(monkeypatch):
    monkeypatch.setenv("PETIK_TEST_ALLOW_FALLBACK", "1")
    fx_payload = {
        "tweet": {
            "text": "Sample clip from X\nsecond line",
            "author": {"name": "ClipUser"},
            "media": {
                "videos": [
                    {
                        "url": "https://video.twimg.com/ext_tw_video/123/pu/vid/720x1280/sample.mp4",
                        "thumbnail_url": "https://pbs.twimg.com/ext_tw_video_thumb/123.jpg",
                        "width": 720,
                        "height": 1280,
                    }
                ]
            },
        }
    }
    with patch.object(
        petik_app.httpx,
        "get",
        side_effect=[_fake_resp(502, {}), _fake_resp(200, fx_payload)],
    ):
        info = petik_app._try_vxtwitter_extract("https://x.com/ClipUser/status/1899999999999999999")
    assert info is not None
    assert info["title"] == "Sample clip from X"
    assert info["uploader"] == "ClipUser"
    assert info["_petik_fallback"] == "vxtwitter"
    assert info["formats"][0]["ext"] == "mp4"


def test_tikwm_fallback(monkeypatch):
    monkeypatch.setenv("PETIK_TEST_ALLOW_FALLBACK", "1")
    tikwm_payload = {
        "code": 0,
        "data": {
            "id": "7345678901234567890",
            "title": "Cool TikTok Dance",
            "duration": 28,
            "cover": "https://p16-sign.tiktokcdn.com/cover.jpg",
            "hdplay": "https://v16m.tiktokcdn.com/hd.mp4",
            "play": "https://v16m.tiktokcdn.com/sd.mp4",
            "music": "https://sf16.tiktokcdn.com/audio.mp3",
            "author": {"nickname": "DancerID"},
        },
    }
    with patch.object(petik_app.httpx, "get", return_value=_fake_resp(200, tikwm_payload)):
        info = petik_app._try_tikwm_extract("https://www.tiktok.com/@dancerid/video/7345678901234567890")
    assert info is not None
    assert info["title"] == "Cool TikTok Dance"
    assert info["uploader"] == "DancerID"
    assert info["duration"] == 28
    assert info["_petik_fallback"] == "tikwm"
    assert len(info["formats"]) == 3
    assert any(f["ext"] == "mp3" and f["vcodec"] == "none" for f in info["formats"])


def test_share_text_and_google_redirect_unwrap():
    url1, plat1 = petik_app._normalise_and_validate("Lihat video keren ini! https://vt.tiktok.com/ZS1234567/ keren banget")
    assert plat1 == "tiktok"
    assert url1 == "https://vt.tiktok.com/ZS1234567/"

    url2, plat2 = petik_app._normalise_and_validate(
        "https://www.google.com/url?q=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3DdQw4w9WgXcQ&sa=U"
    )
    assert plat2 == "youtube"
    assert url2 == "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

    url3, plat3 = petik_app._normalise_and_validate("https://www.google.co.id/amp/s/www.dailymotion.com/video/x8abcde")
    assert plat3 == "dailymotion"
    assert url3 == "https://www.dailymotion.com/video/x8abcde"


def test_dailymotion_metadata_fallback(monkeypatch):
    monkeypatch.setenv("PETIK_TEST_ALLOW_FALLBACK", "1")
    dm_payload = {
        "title": "Dailymotion Clip",
        "duration": 92,
        "owner": {"screenname": "DMCreator"},
        "posters": {"720": "https://s1.dmcdn.net/v/poster720.jpg"},
        "qualities": {
            "720": [{"type": "video/mp4", "url": "https://cdn.dailymotion.com/video/720.mp4"}],
            "auto": [{"type": "application/x-mpegURL", "url": "https://cdn.dailymotion.com/hls/master.m3u8"}],
        },
    }
    with patch.object(petik_app.httpx, "get", return_value=_fake_resp(200, dm_payload)):
        info = petik_app._try_dailymotion_extract("https://dai.ly/x8abcde")
    assert info is not None
    assert info["id"] == "x8abcde"
    assert info["title"] == "Dailymotion Clip"
    assert info["uploader"] == "DMCreator"
    assert info["_petik_fallback"] == "dailymotion_metadata"
    assert len(info["formats"]) == 2


def test_youtube_piped_fallback(monkeypatch):
    monkeypatch.setenv("PETIK_TEST_ALLOW_FALLBACK", "1")
    piped_payload = {
        "title": "Piped Song",
        "uploader": "ChannelID",
        "duration": 210,
        "thumbnailUrl": "https://i.ytimg.com/vi/dQw4w9WgXcQ/hqdefault.jpg",
        "audioStreams": [
            {"url": "https://pipedproxy.example/audio.m4a", "mimeType": "audio/mp4", "bitrate": 131000, "codec": "mp4a.40.2"}
        ],
        "videoStreams": [
            {"url": "https://pipedproxy.example/video360.mp4", "height": 360, "videoOnly": False, "codec": "avc1"}
        ],
    }
    with patch.object(petik_app.httpx, "get", return_value=_fake_resp(200, piped_payload)):
        info = petik_app._try_youtube_piped_fallback("https://youtu.be/dQw4w9WgXcQ")
    assert info is not None
    assert info["id"] == "dQw4w9WgXcQ"
    assert info["title"] == "Piped Song"
    assert info["_petik_youtube_client"] == "piped_fallback"
    assert len(info["formats"]) == 2


