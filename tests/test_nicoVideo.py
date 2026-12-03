# -*- coding: utf-8 -*-
import sys
try:
    sys.path.append("~/../src")
finally:
    from requester import nicoVideo as nv

normal_video = nv.NicoVideo("sm9")
non_exists_video = nv.NicoVideo("sm0")
deleted_video = nv.NicoVideo("sm1")
normal_video_from_string = nv.NicoVideo("abc123sm9abc123")
non_exists_video_from_string = nv.NicoVideo("abc123sm0abc123")
invalid_uri_video = nv.NicoVideo("abc123abc123abc123")

validVideos = [
    normal_video,
    normal_video_from_string,
]

invalidVideos = [
    non_exists_video,
    non_exists_video_from_string,
    invalid_uri_video,
]

deletedVideos = [
    deleted_video,
]


def test_id():
    for video in validVideos:
        assert str(video) == "sm9"
    for video in invalidVideos:
        assert str(video) == "sm0"
    for video in deletedVideos:
        assert str(video) == "sm1"


def test_isExists():
    for video in validVideos:
        assert video.isExists
    for video in invalidVideos + deletedVideos:
        assert not video.isExists


def test_title():
    for video in validVideos:
        assert video.title == "新・豪血寺一族 -煩悩解放 - レッツゴー！陰陽師"
    for video in invalidVideos + deletedVideos:
        assert video.title is None


def test_watchUrl():
    for video in validVideos:
        assert video.watchUrl == "https://www.nicovideo.jp/watch/sm9"
    for video in invalidVideos + deletedVideos:
        assert video.watchUrl is None


def test_thumbnailUrl():
    for video in validVideos:
        assert video.thumbnailUrl == "https://nicovideo.cdn.nimg.jp/thumbnails/9/9"
    for video in invalidVideos + deletedVideos:
        assert video.thumbnailUrl is None


def test_genre():
    for video in validVideos:
        assert video.genre == "未設定"
    for video in invalidVideos + deletedVideos:
        assert video.genre is None


def test_ss_prefix_video_id_supported():
    from unittest.mock import Mock, patch

    xml_body = b"""<?xml version="1.0" encoding="UTF-8"?>
    <nicovideo_thumb_response status="ok">
      <thumb>
        <video_id>ss47103572</video_id>
        <title>Test SS Video</title>
        <watch_url>https://www.nicovideo.jp/watch/ss47103572</watch_url>
        <thumbnail_url>https://nicovideo.cdn.nimg.jp/thumbnails/47103572/47103572</thumbnail_url>
        <length>0:53</length>
        <genre>\xe9\x9f\xb3\xe6\xa5\xbd\xe3\x83\xbb\xe3\x82\xb5\xe3\x82\xa6\xe3\x83\xb3\xe3\x83\x89</genre>
        <tags><tag>VOCALOID</tag></tags>
      </thumb>
    </nicovideo_thumb_response>"""
    mock_resp = Mock()
    mock_resp.content = xml_body
    mock_resp.raise_for_status.return_value = None

    with patch("requester.nicoVideo.get", return_value=mock_resp) as mock_get:
        video = nv.NicoVideo("https://www.nicovideo.jp/watch/ss47103572")

    mock_get.assert_called_once()
    assert str(video) == "ss47103572"
    assert video.isExists is True
    assert video.lengthSeconds == 53
    assert video.tags == ["VOCALOID"]
