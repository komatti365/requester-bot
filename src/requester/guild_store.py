import json
import logging
import os
import re
import threading
import time
from typing import Any, Optional

from decouple import UndefinedValueError
from requests import get, patch, post

logger = logging.getLogger(__name__)

LOG_CATEGORIES: dict[str, str] = {
    "videoinfo": "動画紹介ログ（再生中動画情報）",
    "request_skip": "リクエストスキップ通知",
    "event_pickup": "イベントピックアップ通知（開始・更新・終了）",
    "pickup": "新着ピックアップ通知（開始・終了）",
    "live_status": "放送枠ステータス通知（枠予約・枠終了）",
}

VALID_LOG_FORMATS: tuple[str, ...] = ("text", "embed")

DEFAULT_VIDEOINFO_TEMPLATE = (
    "再生中:{title}\n"
    "https://nico.ms/{id} #{id}\n"
    "再生時間:{length} 再生数:{view} コメント:{comment} マイリスト:{mylist}"
)

_CATEGORY_STYLE: dict[str, tuple[str, int]] = {
    "videoinfo": ("▶️ 現在再生中の動画", 0x3498DB),
    "request_skip": ("⚠️ リクエストスキップ通知", 0xE67E22),
    "event_pickup": ("🎉 イベントピックアップ通知", 0x9B59B6),
    "pickup": ("🆕 新着ピックアップ通知", 0x1ABC9C),
    "live_status": ("📡 放送枠ステータス通知", 0x2ECC71),
}


def derive_collection_uri(db_uri: str, collection: str) -> str:
    base = str(db_uri).rstrip("/")
    if base.endswith("/requests"):
        return base[:-9] + f"/{collection}"
    return base + f"/{collection}"


def get_db_headers(config_obj) -> dict[str, str]:
    db_key_file = os.environ.get("REQBOT_DB_KEY_FILE")
    db_key = None
    if db_key_file and os.path.exists(db_key_file):
        with open(db_key_file, "r", encoding="utf-8") as f:
            db_key = f.read().strip()
    if not db_key:
        try:
            db_key = config_obj("REQBOT_DB_KEY", cast=str, default="")
        except Exception:
            db_key = ""
    return {
        "x-apikey": str(db_key or ""),
        "cache-control": "no-cache",
    }


def _safe_json_loads(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (list, dict)):
        return raw
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, type(default)) else default
    except Exception:
        return default


def _normalize_channel_list(channels: Any) -> list[str]:
    if not isinstance(channels, list):
        return []
    seen: set[str] = set()
    result: list[str] = []
    for ch in channels:
        s = str(ch).strip()
        if s.isdigit() and s not in seen:
            seen.add(s)
            result.append(s)
    return result


def _normalize_log_routes(routes: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(routes, dict):
        return {}
    normalized: dict[str, dict[str, Any]] = {}
    for category, cfg in routes.items():
        if category not in LOG_CATEGORIES or not isinstance(cfg, dict):
            continue
        ch_id = str(cfg.get("channel_id") or "").strip()
        fmt = str(cfg.get("format") or "text").strip().lower()
        if fmt not in VALID_LOG_FORMATS:
            fmt = "text"
        entry: dict[str, Any] = {
            "enabled": bool(cfg.get("enabled", False)) and ch_id.isdigit(),
            "channel_id": ch_id if ch_id.isdigit() else "",
            "format": fmt,
        }
        template = cfg.get("template")
        if isinstance(template, str) and template.strip():
            entry["template"] = template
        normalized[category] = entry
    return normalized


class GuildSettingsStore:
    """Discord サーバーごとの追加リクエストチャンネルおよびログ配信設定を DB 経由で管理する。"""

    def __init__(self, config_obj, cache_ttl: float = 30.0) -> None:
        self._config = config_obj
        self._cache_ttl = cache_ttl
        self._lock = threading.Lock()
        self._by_guild: dict[str, dict[str, Any]] = {}
        self._extra_channel_ids: set[int] = set()
        self._loaded_at: float = 0.0
        self._unsupported: bool = False

    def _get_collection_uri(self) -> Optional[str]:
        try:
            db_uri = self._config("REQBOT_DB_URI", cast=str)
        except UndefinedValueError:
            return None
        if not db_uri:
            return None
        return derive_collection_uri(str(db_uri), "discord_guild_settings")

    def _rebuild_channel_index_locked(self) -> None:
        ids: set[int] = set()
        for entry in self._by_guild.values():
            for ch_str in entry.get("extra_channels", []):
                if str(ch_str).isdigit():
                    ids.add(int(ch_str))
        self._extra_channel_ids = ids

    def refresh(self, force: bool = False) -> bool:
        with self._lock:
            if not force and self._loaded_at > 0 and (time.monotonic() - self._loaded_at) < self._cache_ttl:
                return True
            if self._unsupported and not force:
                return False

        uri = self._get_collection_uri()
        if not uri:
            return False

        headers = get_db_headers(self._config)
        try:
            resp = get(uri, headers=headers, params={"max": 1000}, timeout=10)
            if resp.status_code == 404:
                with self._lock:
                    self._unsupported = True
                logger.info("discord_guild_settings エンドポイントが未対応のため、ギルド設定の取得をスキップします。")
                return False
            resp.raise_for_status()
            docs = resp.json()
            new_map: dict[str, dict[str, Any]] = {}
            if isinstance(docs, list):
                for doc in docs:
                    if not isinstance(doc, dict):
                        continue
                    guild_id = str(doc.get("guildId") or "").strip()
                    if not guild_id:
                        continue
                    extra_channels = _normalize_channel_list(
                        _safe_json_loads(doc.get("extraRequestChannels"), [])
                    )
                    log_routes = _normalize_log_routes(
                        _safe_json_loads(doc.get("logRoutes"), {})
                    )
                    new_map[guild_id] = {
                        "_id": str(doc.get("_id")) if doc.get("_id") is not None else None,
                        "extra_channels": extra_channels,
                        "log_routes": log_routes,
                    }
            with self._lock:
                self._by_guild = new_map
                self._rebuild_channel_index_locked()
                self._loaded_at = time.monotonic()
                self._unsupported = False
            return True
        except Exception as err:
            logger.error("ギルド設定の取得に失敗しました: %s", err)
            return False

    def is_extra_request_channel(self, channel_id: int) -> bool:
        with self._lock:
            return int(channel_id) in self._extra_channel_ids

    def get_guild_settings(self, guild_id: int | str) -> dict[str, Any]:
        gid = str(guild_id)
        with self._lock:
            entry = self._by_guild.get(gid)
            if not entry:
                return {"_id": None, "extra_channels": [], "log_routes": {}}
            return {
                "_id": entry.get("_id"),
                "extra_channels": list(entry.get("extra_channels", [])),
                "log_routes": {k: dict(v) for k, v in entry.get("log_routes", {}).items()},
            }

    def _upsert_guild_locked(self, gid: str, extra_channels: list[str], log_routes: dict[str, dict[str, Any]]) -> None:
        uri = self._get_collection_uri()
        if not uri:
            raise RuntimeError("REQBOT_DB_URI が設定されていません。")
        headers = get_db_headers(self._config)
        existing = self._by_guild.get(gid)
        doc_id = existing.get("_id") if existing else None

        if not doc_id:
            # 起動直後やキャッシュ競合に備えて対象guildのレコード有無をDBで確認する
            check_resp = get(
                uri,
                headers=headers,
                params={"q": json.dumps({"guildId": gid}), "max": 1},
                timeout=10,
            )
            if check_resp.status_code == 404:
                self._unsupported = True
                raise RuntimeError("DBプロキシが discord_guild_settings コレクションに未対応です。")
            check_resp.raise_for_status()
            rows = check_resp.json()
            if isinstance(rows, list) and rows:
                doc_id = str(rows[0].get("_id"))

        payload_body = {
            "extraRequestChannels": json.dumps(extra_channels, ensure_ascii=False),
            "logRoutes": json.dumps(log_routes, ensure_ascii=False),
        }

        if doc_id:
            resp = patch(f"{uri}/{doc_id}", json=payload_body, headers=headers, timeout=10)
            resp.raise_for_status()
            saved = resp.json()
            saved_id = str(saved.get("_id") or doc_id) if isinstance(saved, dict) else str(doc_id)
        else:
            create_body = {"guildId": gid, **payload_body}
            resp = post(uri, json=create_body, headers=headers, timeout=10)
            resp.raise_for_status()
            saved = resp.json()
            saved_id = (
                str(saved[0].get("_id"))
                if isinstance(saved, list) and saved
                else (str(saved.get("_id")) if isinstance(saved, dict) and saved.get("_id") is not None else None)
            )

        self._by_guild[gid] = {
            "_id": saved_id,
            "extra_channels": list(extra_channels),
            "log_routes": {k: dict(v) for k, v in log_routes.items()},
        }
        self._rebuild_channel_index_locked()
        self._loaded_at = time.monotonic()
        self._unsupported = False

    def add_request_channel(self, guild_id: int | str, channel_id: int | str) -> tuple[bool, list[str]]:
        gid = str(guild_id)
        cid = str(channel_id).strip()
        if not cid.isdigit():
            raise ValueError("チャンネルIDが不正です。")
        with self._lock:
            current = self._by_guild.get(gid, {"extra_channels": [], "log_routes": {}})
            channels = list(current.get("extra_channels", []))
            if cid in channels:
                return False, channels
            channels.append(cid)
            routes = {k: dict(v) for k, v in current.get("log_routes", {}).items()}
            self._upsert_guild_locked(gid, channels, routes)
            return True, list(channels)

    def remove_request_channel(self, guild_id: int | str, channel_id: int | str) -> tuple[bool, list[str]]:
        gid = str(guild_id)
        cid = str(channel_id).strip()
        with self._lock:
            current = self._by_guild.get(gid, {"extra_channels": [], "log_routes": {}})
            channels = list(current.get("extra_channels", []))
            if cid not in channels:
                return False, channels
            channels = [c for c in channels if c != cid]
            routes = {k: dict(v) for k, v in current.get("log_routes", {}).items()}
            self._upsert_guild_locked(gid, channels, routes)
            return True, list(channels)

    def set_log_route(
        self,
        guild_id: int | str,
        category: str,
        *,
        channel_id: Optional[str] = None,
        enabled: Optional[bool] = None,
        fmt: Optional[str] = None,
        template: Optional[str] = None,
        clear_template: bool = False,
    ) -> dict[str, dict[str, Any]]:
        targets = list(LOG_CATEGORIES.keys()) if category == "all" else [category]
        for target in targets:
            if target not in LOG_CATEGORIES:
                raise ValueError(f"不明なログカテゴリです: {target}")
        if fmt is not None and fmt not in VALID_LOG_FORMATS:
            raise ValueError(f"出力形式は {', '.join(VALID_LOG_FORMATS)} のいずれかを指定してください。")
        if channel_id is not None and not str(channel_id).strip().isdigit():
            raise ValueError("チャンネルIDが不正です。")

        gid = str(guild_id)
        with self._lock:
            current = self._by_guild.get(gid, {"extra_channels": [], "log_routes": {}})
            channels = list(current.get("extra_channels", []))
            routes = {k: dict(v) for k, v in current.get("log_routes", {}).items()}

            for target in targets:
                entry = dict(routes.get(target, {"enabled": False, "channel_id": "", "format": "text"}))
                if channel_id is not None:
                    entry["channel_id"] = str(channel_id).strip()
                if fmt is not None:
                    entry["format"] = fmt
                if enabled is not None:
                    if enabled and not str(entry.get("channel_id") or "").isdigit():
                        raise ValueError(f"カテゴリ '{target}' の送信先チャンネルが未設定です。先に /log-config set でチャンネルを指定してください。")
                    entry["enabled"] = bool(enabled)
                if clear_template:
                    entry.pop("template", None)
                elif template is not None:
                    cleaned_tpl = template.strip()
                    if cleaned_tpl:
                        entry["template"] = cleaned_tpl
                    else:
                        entry.pop("template", None)
                routes[target] = entry

            self._upsert_guild_locked(gid, channels, routes)
            return {k: dict(v) for k, v in routes.items()}

    def reset_log_route(self, guild_id: int | str, category: str) -> dict[str, dict[str, Any]]:
        targets = list(LOG_CATEGORIES.keys()) if category == "all" else [category]
        for target in targets:
            if target not in LOG_CATEGORIES:
                raise ValueError(f"不明なログカテゴリです: {target}")

        gid = str(guild_id)
        with self._lock:
            current = self._by_guild.get(gid, {"extra_channels": [], "log_routes": {}})
            channels = list(current.get("extra_channels", []))
            routes = {k: dict(v) for k, v in current.get("log_routes", {}).items()}
            for target in targets:
                routes.pop(target, None)
            self._upsert_guild_locked(gid, channels, routes)
            return {k: dict(v) for k, v in routes.items()}

    def get_all_log_targets(self, event_type: str) -> list[tuple[str, str, dict[str, Any]]]:
        if event_type not in LOG_CATEGORIES:
            return []
        targets: list[tuple[str, str, dict[str, Any]]] = []
        with self._lock:
            for gid, entry in self._by_guild.items():
                route = entry.get("log_routes", {}).get(event_type)
                if not isinstance(route, dict):
                    continue
                ch_id = str(route.get("channel_id") or "").strip()
                if route.get("enabled") and ch_id.isdigit():
                    targets.append((gid, ch_id, dict(route)))
        return targets


def fetch_latest_notification_id(config_obj) -> Optional[int]:
    try:
        db_uri = config_obj("REQBOT_DB_URI", cast=str)
    except UndefinedValueError:
        return None
    if not db_uri:
        return None

    url = derive_collection_uri(str(db_uri), "bot_notifications")
    headers = get_db_headers(config_obj)
    try:
        resp = get(
            url,
            headers=headers,
            params={"h": json.dumps({"$orderby": {"_id": -1}}), "max": 1},
            timeout=10,
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        rows = resp.json()
        if isinstance(rows, list) and rows:
            raw_id = rows[0].get("_id")
            if raw_id is not None and str(raw_id).isdigit():
                return int(str(raw_id))
        return 0
    except Exception as err:
        logger.error("最新通知IDの取得に失敗しました: %s", err)
        return None


def fetch_notifications_since(config_obj, after_id: int, limit: int = 50) -> Optional[list[dict[str, Any]]]:
    try:
        db_uri = config_obj("REQBOT_DB_URI", cast=str)
    except UndefinedValueError:
        return None
    if not db_uri:
        return None

    url = derive_collection_uri(str(db_uri), "bot_notifications")
    headers = get_db_headers(config_obj)
    try:
        resp = get(
            url,
            headers=headers,
            params={
                "q": json.dumps({"_id": {"$gt": int(after_id)}}),
                "h": json.dumps({"$orderby": {"_id": 1}}),
                "max": int(limit),
            },
            timeout=10,
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        rows = resp.json()
        return rows if isinstance(rows, list) else []
    except Exception as err:
        logger.error("公開通知のポーリングに失敗しました: %s", err)
        return None


def render_videoinfo_text(template: str, payload: Optional[dict[str, Any]], fallback_message: str) -> str:
    if not payload or not isinstance(payload, dict):
        return fallback_message
    video_id = str(payload.get("id") or "")
    text = str(template).replace("\\n", "\n")
    mapping = {
        "id": video_id,
        "title": str(payload.get("title") or ""),
        "length": str(payload.get("length") or ""),
        "view": str(payload.get("view_counter", 0)),
        "comment": str(payload.get("comment_num", 0)),
        "mylist": str(payload.get("mylist_counter", 0)),
        "description": str(payload.get("description") or ""),
        "username": str(payload.get("user_nickname") or ""),
        "url": str(payload.get("url") or (f"https://nico.ms/{video_id}" if video_id else "")),
    }
    return re.sub(
        r"\{(id|title|length|view|comment|mylist|description|username|url)\}",
        lambda m: mapping[m.group(1)],
        text,
    )


def build_notification_send_kwargs(
    event_type: str,
    message: str,
    payload: Optional[dict[str, Any]],
    route_cfg: dict[str, Any],
    discord_mod,
) -> dict[str, Any]:
    fmt = str(route_cfg.get("format") or "text").lower()
    template = route_cfg.get("template")
    if event_type == "videoinfo" and isinstance(template, str) and template.strip():
        rendered_text = render_videoinfo_text(template, payload, message)
    else:
        rendered_text = str(message)

    allowed_mentions = discord_mod.AllowedMentions.none()

    if fmt == "embed":
        author_label, color_value = _CATEGORY_STYLE.get(
            event_type,
            ("📢 放送通知", 0x95A5A6),
        )
        if event_type == "videoinfo" and isinstance(payload, dict) and payload.get("id"):
            video_id = str(payload.get("id"))
            title = str(payload.get("title") or video_id)[:256]
            watch_url = f"https://www.nicovideo.jp/watch/{video_id}"
            embed = discord_mod.Embed(title=title, url=watch_url, color=color_value)
            embed.set_author(name=author_label)
            thumb = str(payload.get("thumbnail_url") or "")
            if thumb.startswith("https://"):
                embed.set_thumbnail(url=thumb)
            if isinstance(template, str) and template.strip():
                embed.description = rendered_text[:4096]
            else:
                length = str(payload.get("length") or "-")
                view = payload.get("view_counter", 0)
                comment = payload.get("comment_num", 0)
                mylist = payload.get("mylist_counter", 0)
                user = str(payload.get("user_nickname") or "").strip()
                lines = [
                    f"⏱ 再生時間: `{length}` | ▶️ 再生数: `{view}` | 💬 コメント: `{comment}` | 📁 マイリスト: `{mylist}`",
                    f"🔗 https://nico.ms/{video_id} `#{video_id}`",
                ]
                if user:
                    lines.append(f"👤 投稿者: {user}")
                embed.description = "\n".join(lines)[:4096]
        else:
            embed = discord_mod.Embed(
                description=rendered_text[:4096],
                color=color_value,
            )
            embed.set_author(name=author_label)
        embed.set_footer(text="Powered by NUCOSen")
        return {"embed": embed, "allowed_mentions": allowed_mentions}

    content = rendered_text
    if len(content) > 2000:
        content = content[:1997] + "..."
    return {"content": content, "allowed_mentions": allowed_mentions}
