import json
from unittest.mock import Mock, patch

import pytest

from requester.guild_store import (
    GuildSettingsStore,
    build_notification_send_kwargs,
    fetch_latest_notification_id,
    fetch_notifications_since,
    render_videoinfo_text,
)


def _make_config(values=None):
    data = {
        "REQBOT_DB_URI": "http://127.0.0.1:8888/rest/requests",
        "REQBOT_DB_KEY": "test-key",
    }
    if values:
        data.update(values)

    def _cfg(key, default=None, cast=None):
        val = data.get(key, default)
        if cast is str and val is not None:
            return str(val)
        return val

    return _cfg


def _resp(status_code, payload):
    r = Mock()
    r.status_code = status_code
    r.json.return_value = payload
    r.raise_for_status.return_value = None
    return r


def test_guild_store_extra_request_channels_and_upsert():
    store = GuildSettingsStore(_make_config())

    # 1. Refresh from DB (empty)
    with patch("requester.guild_store.get", return_value=_resp(200, [])):
        assert store.refresh(force=True) is True
        assert store.is_extra_request_channel(1001) is False

    # 2. Add channel (POST new doc because guild not in DB yet)
    with patch("requester.guild_store.get", return_value=_resp(200, [])), patch(
        "requester.guild_store.post",
        return_value=_resp(201, {"_id": "42", "guildId": "g1"}),
    ) as mock_post:
        added, channels = store.add_request_channel("g1", 1001)

    assert added is True
    assert channels == ["1001"]
    assert store.is_extra_request_channel(1001) is True
    mock_post.assert_called_once()

    # Duplicate add returns False without DB write
    added_dup, channels_dup = store.add_request_channel("g1", "1001")
    assert added_dup is False
    assert channels_dup == ["1001"]

    # 3. Add 2nd channel (PATCH existing doc_id=42)
    with patch(
        "requester.guild_store.patch",
        return_value=_resp(200, {"_id": "42"}),
    ) as mock_patch:
        added2, channels2 = store.add_request_channel("g1", 1002)

    assert added2 is True
    assert channels2 == ["1001", "1002"]
    assert store.is_extra_request_channel(1002) is True
    mock_patch.assert_called_once()
    assert mock_patch.call_args.args[0].endswith("/discord_guild_settings/42")

    # 4. Remove 1st channel
    with patch(
        "requester.guild_store.patch",
        return_value=_resp(200, {"_id": "42"}),
    ):
        removed, channels3 = store.remove_request_channel("g1", 1001)

    assert removed is True
    assert channels3 == ["1002"]
    assert store.is_extra_request_channel(1001) is False
    assert store.is_extra_request_channel(1002) is True


def test_guild_store_404_graceful_fallback():
    store = GuildSettingsStore(_make_config())
    with patch("requester.guild_store.get", return_value=_resp(404, {})):
        assert store.refresh(force=True) is False
    assert store.is_extra_request_channel(9999) is False


def test_log_routes_all_single_reset_and_multi_guild_targets():
    store = GuildSettingsStore(_make_config())

    with patch("requester.guild_store.get", return_value=_resp(200, [])), patch(
        "requester.guild_store.post",
        return_value=_resp(201, {"_id": "1"}),
    ):
        routes = store.set_log_route(
            "guild_a",
            "all",
            channel_id="5001",
            enabled=True,
            fmt="embed",
        )

    assert len(routes) == 5
    assert routes["videoinfo"]["enabled"] is True
    assert routes["videoinfo"]["format"] == "embed"

    with patch("requester.guild_store.patch", return_value=_resp(200, {"_id": "1"})):
        store.set_log_route("guild_a", "videoinfo", template="NOW: {title} ({id})")
        store.reset_log_route("guild_a", "pickup")

    with patch("requester.guild_store.get", return_value=_resp(200, [])), patch(
        "requester.guild_store.post",
        return_value=_resp(201, {"_id": "2"}),
    ):
        store.set_log_route(
            "guild_b",
            "videoinfo",
            channel_id="6001",
            enabled=True,
            fmt="text",
        )

    targets_video = store.get_all_log_targets("videoinfo")
    assert len(targets_video) == 2
    assert {t[0] for t in targets_video} == {"guild_a", "guild_b"}

    targets_pickup = store.get_all_log_targets("pickup")
    assert targets_pickup == []

    # Toggle ON without channel raises ValueError
    with pytest.raises(ValueError):
        store.set_log_route("guild_b", "request_skip", enabled=True)


def test_render_and_build_notification_send_kwargs():
    class FakeEmbed:
        def __init__(self, title=None, url=None, color=None, description=None):
            self.title = title
            self.url = url
            self.color = color
            self.description = description
            self.author = None
            self.thumbnail = None
            self.footer = None

        def set_author(self, name):
            self.author = name

        def set_thumbnail(self, url):
            self.thumbnail = url

        def set_footer(self, text):
            self.footer = text

    class FakeAllowedMentions:
        @staticmethod
        def none():
            return "NO_MENTIONS"

    class FakeDiscord:
        Embed = FakeEmbed
        AllowedMentions = FakeAllowedMentions

    payload = {
        "id": "sm123",
        "title": "テスト楽曲",
        "length": "3:45",
        "view_counter": 100,
        "comment_num": 5,
        "mylist_counter": 10,
        "user_nickname": "作者",
        "thumbnail_url": "https://nicovideo.cdn.nimg.jp/thumbnails/123/123",
        "url": "https://nico.ms/sm123",
    }

    rendered = render_videoinfo_text("曲: {title}\\n{url} by {username}", payload, "fallback")
    assert rendered == "曲: テスト楽曲\nhttps://nico.ms/sm123 by 作者"
    assert render_videoinfo_text("x", None, "fallback") == "fallback"

    # Text mode with long message caps at 2000 chars
    long_msg = "A" * 2500
    text_kwargs = build_notification_send_kwargs(
        "live_status",
        long_msg,
        None,
        {"format": "text"},
        FakeDiscord,
    )
    assert len(text_kwargs["content"]) == 2000
    assert text_kwargs["content"].endswith("...")
    assert text_kwargs["allowed_mentions"] == "NO_MENTIONS"

    # Embed mode for videoinfo
    embed_kwargs = build_notification_send_kwargs(
        "videoinfo",
        "fallback",
        payload,
        {"format": "embed"},
        FakeDiscord,
    )
    emb = embed_kwargs["embed"]
    assert emb.title == "テスト楽曲"
    assert emb.url == "https://www.nicovideo.jp/watch/sm123"
    assert emb.thumbnail == "https://nicovideo.cdn.nimg.jp/thumbnails/123/123"
    assert embed_kwargs["allowed_mentions"] == "NO_MENTIONS"


def test_notification_polling_helpers():
    cfg = _make_config()
    with patch("requester.guild_store.get", return_value=_resp(200, [{"_id": "15"}])):
        assert fetch_latest_notification_id(cfg) == 15

    with patch("requester.guild_store.get", return_value=_resp(200, [])):
        assert fetch_latest_notification_id(cfg) == 0

    with patch("requester.guild_store.get", return_value=_resp(404, {})):
        assert fetch_latest_notification_id(cfg) is None
        assert fetch_notifications_since(cfg, 10) is None

    rows = [{"_id": "16", "eventType": "pickup", "message": "hi", "payload": json.dumps({"action": "start"})}]
    with patch("requester.guild_store.get", return_value=_resp(200, rows)):
        assert fetch_notifications_since(cfg, 15) == rows
