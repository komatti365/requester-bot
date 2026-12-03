# NOTE : This program requires the 'message_content' intent.

import asyncio
import json
import logging
import os
import re
import time
from typing import Optional

import discord
from decouple import AutoConfig, Config, RepositoryEnv, UndefinedValueError
from discord.ext import tasks
from requests import get, post

from .guild_store import (
    DEFAULT_VIDEOINFO_TEMPLATE,
    LOG_CATEGORIES,
    GuildSettingsStore,
    build_notification_send_kwargs,
    fetch_latest_notification_id,
    fetch_notifications_since,
)
from .nicoVideo import NicoVideo

logger = logging.getLogger(__name__)


_env_path = os.environ.get("REQBOT_ENV_PATH")
if _env_path:
    config = Config(RepositoryEnv(_env_path))
else:
    config = AutoConfig(os.getcwd())

intents = discord.Intents.default()
intents.message_content = True

client = discord.Bot(intents=intents)
guild_store = GuildSettingsStore(config)
VIDEO_ID_PATTERN = re.compile(r"(?:sm|nm|ss)[0-9]+")


# SECTION - イベント定義


@client.event
async def on_ready():
    logger.info(f'We have logged in as {client.user}')
    logo = r"""
    _  _ _  _ ____ ____ ____ ____ _  _
    |\ | |  | |    |  | [__  |___ |\ |
    | \| |__| |___ |__| ___] |___ | \|
    ____ ____ ____    ___  ____ ___
    |__/ |___ |  | __ |__] |  |  |
    |  \ |___ |_\|    |__] |__|  |
    """.splitlines()

    for line in logo:
        logger.info(line)

    await asyncio.to_thread(guild_store.refresh, True)

    if not update_status_loop.is_running():
        update_status_loop.start()
    if not poll_public_notifications_loop.is_running():
        poll_public_notifications_loop.start()


@client.event
async def on_message(message: discord.Message):
    """メッセージ受信イベント

    受信したメッセージのうち、
        1. 自身が送信したものではなく
        2. テキストチャンネル宛に送信されたもので
        3. チャンネルIDが監視対象と一致するもの
    を処理対象とし、
    メッセージをNicoVideoオブジェクトに変換したのち、
    実在するものはリクエストDBに送信した上でリプライ、
    実在しないものはリアクションを追加します

    Args:
        message (discord.Message): 処理するメッセージオブジェクト
    """
    targetChannelId = int(config("REQBOT_WATCH_CHANNEL"))
    is_target_channel = isinstance(message.channel, discord.TextChannel) and (
        message.channel.id == targetChannelId
        or guild_store.is_extra_request_channel(message.channel.id)
    )
    if (
        message.author != client.user
        and not message.author.bot
        and is_target_channel
    ):
        try:
            video = await asyncio.to_thread(NicoVideo, message.content)
        except Exception as e:
            logger.error(f"動画情報の取得に失敗しました: {e}")
            await message.reply("⚠️ 動画情報の取得中にエラーが発生しました。しばらく経ってから再度お試しください。")
            return

        if not video.isExists:
            if video.id != "sm0":
                await message.add_reaction("\u2754")
            return

        # DBから設定を取得し、条件を検証する (Fail-Closed: 設定取得失敗時は受付拒否)
        settings = await asyncio.to_thread(getSettings)
        if settings is None:
            await message.reply("⚠️ 設定サーバーへの接続に失敗したため、現在リクエストを受け付けられません。")
            return

        is_valid, reason = isValidRequest(video, settings)
        if not is_valid:
            # 条件に合わない場合は理由をリプライして終了
            await message.reply(f"⚠️ リクエストを受け付けられませんでした。\n理由: {reason}")
            return

        try:
            await asyncio.to_thread(postRequest, video)
        except Exception as e:
            logger.error(f"リクエスト送信に失敗しました: {e}")
            await message.reply("⚠️ リクエストの登録に失敗しました。しばらく経ってから再度お試しください。")
            return

        successEmbed = getSuccessEmbed(
            videoTitle=video.title or "（タイトル不明）",
            watchUrl=video.watchUrl or "",
            thumbnailUrl=video.thumbnailUrl or
            "https://placehold.jp/333333/cccccc/130x100.png?text=サムネイル%0A取得エラー"
        )
        await message.reply(embed=successEmbed)


# !SECTION - イベント定義　ここまで


def getSuccessEmbed(videoTitle: str, watchUrl: str, thumbnailUrl: str) -> discord.Embed:
    result = discord.Embed()
    result.set_author(name="受付成功：")
    result.title = videoTitle
    result.description = "この動画のリクエストを受け付けました。"
    result.url = watchUrl
    result.colour = discord.Colour.green()
    result.set_thumbnail(url=thumbnailUrl)
    result.set_footer(text="Powered by NUCOSen")
    return result

def getSettings() -> Optional[dict]:
    """DBのAPIから設定を取得する。失敗時は None を返す (Fail-Closed)。"""
    try:
        settings_uri = config("REQBOT_SETTINGS_URI", default="")
        if not settings_uri:
            settings_uri = config("SETTINGS_URL", default="")
            
        if not settings_uri:
            db_uri = config("REQBOT_DB_URI", cast=str)
            if db_uri.endswith("/requests"):
                settings_uri = db_uri[:-9] + "/config"
            else:
                settings_uri = db_uri + "/config"
    except UndefinedValueError:
        return None
        
    db_key_file = os.environ.get("REQBOT_DB_KEY_FILE")
    db_key = None
    if db_key_file and os.path.exists(db_key_file):
        with open(db_key_file, "r", encoding="utf-8") as f:
            db_key = f.read().strip()
    if not db_key:
        db_key = config("REQBOT_DB_KEY", cast=str, default="")
        
    headers = {
        'x-apikey': db_key,
        'cache-control': "no-cache"
    }
    
    try:
        resp = get(url=settings_uri, headers=headers, timeout=10)
        resp.raise_for_status()
        
        documents = resp.json()
        settings = {}
        # JSONの構造が [{"key": "HOGE", "value": "FUGA"}] のような形を想定
        if isinstance(documents, list):
            for doc in documents:
                if "key" in doc and "value" in doc and doc["value"] is not None:
                    settings[doc["key"]] = str(doc["value"])
        return settings
    except Exception as e:
        logger.error(f"DBからの設定取得に失敗しました: {e}")
        return None

def isValidRequest(video: NicoVideo, settings: dict) -> tuple[bool, str]:
    """リクエストされた動画が条件を満たしているか検証する"""
    def get_setting(key: str, default_val: str = "") -> str:
        # 設定エンドポイント(settings)からの最新の設定を最優先し、無ければ環境変数(config)から取得する
        val = settings.get(key)
        if val is not None and val != "":
            return str(val)
        try:
            return str(config(key, default=default_val))
        except Exception:
            return default_val

    try:
        min_duration = int(get_setting("MIN_ALLOWABLE_DURATION", "45"))
    except ValueError:
        min_duration = 45

    try:
        max_duration = int(get_setting("MAX_ALLOWABLE_DURATION", "600"))
    except ValueError:
        max_duration = 600
    
    length_seconds = getattr(video, "lengthSeconds", None)
    if length_seconds is not None:
        if length_seconds < min_duration:
            return False, f"動画が短すぎます（{min_duration}秒以上が必要です）"
        if length_seconds > max_duration:
            return False, f"動画が長すぎます（{max_duration}秒以下が必要です）"
            
    ng_videos = set(filter(None, get_setting("NG_VIDEO_IDS").split(",")))
    if video.id in ng_videos:
        return False, "この動画はリクエストが禁止されています。"
        
    video_tags_attr = getattr(video, "tags", None)
    video_tags = [t.strip() for t in video_tags_attr] if video_tags_attr else []
    video_tags_set = set(video_tags)
    
    # 1. NG_TAGS_EXACT (完全一致NG)
    ng_tags_exact = set(filter(None, [t.strip() for t in get_setting("NG_TAGS_EXACT").split(",")]))
    if len(ng_tags_exact & video_tags_set) > 0:
        return False, "NGタグが含まれているためリクエストできません。"
        
    # 2. NG_TAGS (部分一致NG)
    ng_tags = [t.strip() for t in get_setting("NG_TAGS").split(",") if t.strip()]
    for ng_tag in ng_tags:
        for tag in video_tags:
            if ng_tag in tag:
                return False, f"NGタグ「{ng_tag}」が含まれているためリクエストできません。"

    # 3. REQTAGS_EXACT (完全一致必須)
    req_tags_exact_str = get_setting("REQTAGS_EXACT")
    if req_tags_exact_str:
        req_tags_exact = set(filter(None, [t.strip() for t in req_tags_exact_str.split(",")]))
        if req_tags_exact and not (req_tags_exact & video_tags_set):
            return False, f"リクエストに必要なタグ（{req_tags_exact_str}）が含まれていません。"

    # 4. REQTAGS (部分一致必須)
    req_tags_str = get_setting("REQTAGS")
    if req_tags_str:
        req_tags = [t.strip() for t in req_tags_str.split(",") if t.strip()]
        if req_tags:
            matched = False
            for req_tag in req_tags:
                for tag in video_tags:
                    if req_tag in tag:
                        matched = True
                        break
                if matched:
                    break
            if not matched:
                return False, f"リクエストに必要なタグ（{req_tags_str}）が含まれていません。"
            
    # 5. ジャンルチェック (GENRE_TAGS)
    genre_tags_str = get_setting("GENRE_TAGS")
    if genre_tags_str:
        allowed_genres = [g.strip() for g in genre_tags_str.split(",") if g.strip()]
        if allowed_genres:
            genre_matched = False
            video_genre = getattr(video, "genre", None)
            if video_genre:
                video_genre_clean = video_genre.strip()
                for allowed_genre in allowed_genres:
                    if allowed_genre in video_genre_clean or video_genre_clean in allowed_genre:
                        genre_matched = True
                        break
            if not genre_matched:
                actual_genre = video_genre or "（なし）"
                return False, f"この動画のジャンル（{actual_genre}）はリクエスト対象外です。"
            
    return True, ""

def startDiscordBot():
    DISCORD_TOKEN = config("REQBOT_TOKEN")
    client.run(str(DISCORD_TOKEN))


def postRequest(item: NicoVideo):
    """リクエストをDBに送信する

    Args:
        item (NicoVideo): NicoVideoオブジェクト
    """
    # Get API key from file if specified, otherwise from config
    db_key_file = os.environ.get("REQBOT_DB_KEY_FILE")
    db_key = None
    if db_key_file and os.path.exists(db_key_file):
        with open(db_key_file, "r", encoding="utf-8") as f:
            db_key = f.read().strip()
    if not db_key:
        db_key = config("REQBOT_DB_KEY", cast=str, default="")
        
    headers = {
        'x-apikey': db_key,
        'cache-control': "no-cache"
    }
    resp = post(
        # NOTE - Url MUST be str.
        url=config("REQBOT_DB_URI", cast=str),  # type: ignore
        json={
            "videoId": str(item),
            "title": item.title,
            "thumbnailUrl": item.thumbnailUrl
        }, headers=headers,
        timeout=60
    )
    resp.raise_for_status()


async def fetch_nowplaying() -> dict | None:
    """現在再生中の動画情報をDBのAPIから取得する"""
    db_uri = config("REQBOT_DB_URI", cast=str)
    if db_uri.endswith("/requests"):
        nowplaying_uri = db_uri[:-9] + "/nowplaying"
    else:
        nowplaying_uri = db_uri + "/nowplaying"
        
    db_key_file = os.environ.get("REQBOT_DB_KEY_FILE")
    db_key = None
    if db_key_file and os.path.exists(db_key_file):
        with open(db_key_file, "r", encoding="utf-8") as f:
            db_key = f.read().strip()
    if not db_key:
        db_key = config("REQBOT_DB_KEY", cast=str, default="")
        
    headers = {
        'x-apikey': db_key,
        'cache-control': "no-cache"
    }
    
    try:
        from requests import get as sync_get
        resp = await asyncio.to_thread(sync_get, url=nowplaying_uri, headers=headers, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        
        item = None
        if isinstance(data, list) and len(data) > 0:
            first_element = data[0]
            if isinstance(first_element, dict):
                item = first_element
        elif isinstance(data, dict) and data:
            item = data
        return item
    except Exception as e:
        logger.error(f"Failed to fetch nowplaying: {e}")
        return None


_last_video_id = None
_last_notification_id: Optional[int] = None


@tasks.loop(seconds=15)
async def update_status_loop():
    """15秒ごとに現在再生中の曲を取得し、Botのステータス（アクティビティ）を更新する"""
    global _last_video_id
    try:
        item = await fetch_nowplaying()
        if not item or not item.get("videoId"):
            # 再生中でなければステータスをクリア
            if _last_video_id is not None:
                await client.change_presence(activity=None)
                _last_video_id = None
            return

        video_id = item["videoId"]
        if video_id == _last_video_id:
            # 同じ曲が流れている間はステータス更新をスキップ（レートリミット対策）
            return

        title = item.get("title", "（タイトル不明）")
        duration = item.get("duration", 0)
        remaining = item.get("remainingTime", 0)

        if duration > 0:
            now = time.time()
            elapsed = duration - remaining
            start_time = now - elapsed
            end_time = now + remaining

            activity = discord.Activity(
                type=discord.ActivityType.listening,
                name=title,
                timestamps={"start": int(start_time * 1000), "end": int(end_time * 1000)}
            )
        else:
            activity = discord.Activity(
                type=discord.ActivityType.listening,
                name=title
            )

        await client.change_presence(activity=activity)
        _last_video_id = video_id
    except Exception as e:
        logger.error(f"Failed to update status in loop: {e}")


@tasks.loop(seconds=5)
async def poll_public_notifications_loop():
    """5秒ごとに公開通知イベントをポーリングし、ギルドごとの配信設定に従って送信する"""
    global _last_notification_id
    try:
        await asyncio.to_thread(guild_store.refresh, False)

        if _last_notification_id is None:
            latest_id = await asyncio.to_thread(fetch_latest_notification_id, config)
            if latest_id is None:
                return
            _last_notification_id = latest_id
            return

        events = await asyncio.to_thread(fetch_notifications_since, config, _last_notification_id)
        if not events:
            return

        for ev in events:
            raw_id = ev.get("_id")
            if raw_id is not None and str(raw_id).isdigit():
                _last_notification_id = max(_last_notification_id, int(str(raw_id)))

            event_type = str(ev.get("eventType") or "").strip()
            message = str(ev.get("message") or "")
            raw_payload = ev.get("payload")
            payload = None
            if isinstance(raw_payload, dict):
                payload = raw_payload
            elif isinstance(raw_payload, str) and raw_payload.strip():
                try:
                    parsed = json.loads(raw_payload)
                    if isinstance(parsed, dict):
                        payload = parsed
                except Exception:
                    payload = None

            targets = guild_store.get_all_log_targets(event_type)
            for guild_id, ch_id, route_cfg in targets:
                try:
                    channel = client.get_channel(int(ch_id))
                    if channel is None:
                        channel = await client.fetch_channel(int(ch_id))
                    ch_guild = getattr(channel, "guild", None)
                    if ch_guild is None or str(ch_guild.id) != str(guild_id):
                        continue
                    send_kwargs = build_notification_send_kwargs(
                        event_type, message, payload, route_cfg, discord
                    )
                    await channel.send(**send_kwargs)
                except Exception as send_err:
                    logger.warning(
                        "公開通知のDiscord送信に失敗しました (guild=%s, channel=%s, event=%s): %s",
                        guild_id,
                        ch_id,
                        event_type,
                        send_err,
                    )
    except Exception as e:
        logger.error(f"Failed to poll public notifications: {e}")


# SECTION - スラッシュコマンド定義

@client.slash_command(name="nowplaying", description="現在放送中の動画を表示します")
async def nowplaying_cmd(ctx: discord.ApplicationContext):
    try:
        item = await fetch_nowplaying()
        if not item or not item.get("videoId"):
            await ctx.respond("🎵 現在放送中の曲はありません。", ephemeral=True)
            return
            
        video_id = str(item["videoId"])
        if not VIDEO_ID_PATTERN.fullmatch(video_id):
            await ctx.respond("⚠️ 無効な動画IDが登録されています。", ephemeral=True)
            return
        title = item.get("title", "（タイトル不明）")
        duration = item.get("duration", 0)
        remaining = item.get("remainingTime", 0)
        
        watch_url = f"https://www.nicovideo.jp/watch/{video_id}"
        thumbnail_url = f"https://nicovideo.cdn.nimg.jp/thumbnails/{video_id[2:]}/{video_id[2:]}" if video_id.startswith("sm") else ""
        if not thumbnail_url:
            thumbnail_url = "https://placehold.jp/333333/cccccc/130x100.png?text=No%20Image"
            
        embed = discord.Embed(title=title, url=watch_url, color=discord.Color.blue())
        embed.set_author(name="▶️ 現在再生中の曲")
        embed.set_thumbnail(url=thumbnail_url)
        
        if duration > 0:
            elapsed = duration - remaining
            percent = min(10, max(0, int((elapsed / duration) * 10)))
            bar = "▓" * percent + "░" * (10 - percent)
            
            def format_time(seconds):
                m = seconds // 60
                s = seconds % 60
                return f"{m:02d}:{s:02d}"
                
            embed.description = f"`{bar}` ({format_time(elapsed)} / {format_time(duration)})\n残り時間: 約 {format_time(remaining)}"
        else:
            embed.description = f"動画ID: {video_id}"
            
        embed.set_footer(text="Powered by NUCOSen")
        await ctx.respond(embed=embed)
    except Exception as e:
        logger.error(f"Failed to show nowplaying: {e}")
        await ctx.respond("⚠️ 現在の再生情報の取得に失敗しました。", ephemeral=True)


@client.slash_command(name="queue", description="待機中のキュー一覧を表示します")
async def queue_cmd(ctx: discord.ApplicationContext):
    db_uri = config("REQBOT_DB_URI", cast=str)
    if db_uri.endswith("/requests"):
        queue_uri = db_uri[:-9] + "/queue"
    else:
        queue_uri = db_uri + "/queue"
        
    db_key_file = os.environ.get("REQBOT_DB_KEY_FILE")
    db_key = None
    if db_key_file and os.path.exists(db_key_file):
        with open(db_key_file, "r", encoding="utf-8") as f:
            db_key = f.read().strip()
    if not db_key:
        db_key = config("REQBOT_DB_KEY", cast=str, default="")
        
    headers = {
        'x-apikey': db_key,
        'cache-control': "no-cache"
    }
    
    try:
        from requests import get
        params = {
            "h": json.dumps({"$orderby": {"priority": -1, "_id": 1}}),
            "max": 10,
        }
        resp = await asyncio.to_thread(get, url=queue_uri, headers=headers, params=params, timeout=10)
        resp.raise_for_status()
        queues = resp.json()
        
        if not queues:
            await ctx.respond("🎵 現在キューは空です。リクエストを送ってみましょう！")
            return
            
        embed = discord.Embed(title="📋 待機中のキュー一覧", color=discord.Color.green())
        
        description_lines = []
        for index, item in enumerate(queues):
            video_id = str(item.get("videoId", ""))
            raw_title = str(item.get("title") or video_id)
            if len(raw_title) > 40:
                raw_title = raw_title[:40] + "..."
            safe_title = discord.utils.escape_markdown(raw_title).replace("[", "\\[").replace("]", "\\]").replace("(", "\\(").replace(")", "\\)")
            priority_str = "⭐ [優先] " if item.get("priority") else ""
            if VIDEO_ID_PATTERN.fullmatch(video_id):
                description_lines.append(f"**{index + 1}.** {priority_str}[{safe_title}](https://www.nicovideo.jp/watch/{video_id})")
            else:
                description_lines.append(f"**{index + 1}.** {priority_str}{safe_title}")
            
        embed.description = "\n".join(description_lines)
        embed.set_footer(text=f"合計 {len(queues)} 件の待機曲があります。")
        await ctx.respond(embed=embed)
    except Exception as e:
        logger.error(f"Failed to fetch queue: {e}")
        await ctx.respond("⚠️ キュー情報の取得に失敗しました。", ephemeral=True)


# SECTION - 管理者用スラッシュコマンド定義


def _is_guild_admin(ctx: discord.ApplicationContext) -> bool:
    if ctx.guild is None or ctx.author is None:
        return False
    if getattr(ctx.guild, "owner_id", None) == getattr(ctx.author, "id", None):
        return True
    perms = getattr(ctx.author, "guild_permissions", None)
    return bool(perms and perms.administrator)


def _missing_bot_perms_warning(channel: discord.TextChannel, *, require_embed: bool = False, require_history: bool = False) -> str:
    guild = getattr(channel, "guild", None)
    me = getattr(guild, "me", None) if guild else None
    if me is None:
        return ""
    perms = channel.permissions_for(me)
    missing = []
    if not getattr(perms, "view_channel", True):
        missing.append("チャンネルを見る")
    if not getattr(perms, "send_messages", True):
        missing.append("メッセージを送信")
    if require_embed and not getattr(perms, "embed_links", True):
        missing.append("埋め込みリンク")
    if require_history and not getattr(perms, "read_message_history", True):
        missing.append("メッセージ履歴を読む")
    if not missing:
        return ""
    return f"\n⚠️ 注意: Botに以下の権限が不足している可能性があります: {', '.join(missing)}"


_CATEGORY_CHOICES = [
    discord.OptionChoice(name=f"{label} ({key})", value=key)
    for key, label in LOG_CATEGORIES.items()
]
_CATEGORY_CHOICES_WITH_ALL = [
    discord.OptionChoice(name="すべてのカテゴリ (all)", value="all"),
    *_CATEGORY_CHOICES,
]
_FORMAT_CHOICES = [
    discord.OptionChoice(name="テキスト (text)", value="text"),
    discord.OptionChoice(name="埋め込み Embed (embed)", value="embed"),
]

request_channel_group = client.create_group(
    "request-channel",
    "追加のリクエスト受付チャンネルを管理します（管理者のみ）",
    default_member_permissions=discord.Permissions(administrator=True),
    contexts={discord.InteractionContextType.guild},
)


@request_channel_group.command(name="add", description="リクエスト受付対象のチャンネルを追加します")
async def request_channel_add(
    ctx: discord.ApplicationContext,
    channel: discord.Option(
        discord.TextChannel,
        "追加するテキストチャンネル（省略時はこのチャンネル）",
        required=False,
    ) = None,
):
    if not _is_guild_admin(ctx):
        await ctx.respond("⚠️ このコマンドはサーバー管理者のみ実行できます。", ephemeral=True)
        return

    target = channel or ctx.channel
    if not isinstance(target, discord.TextChannel) or target.guild.id != ctx.guild.id:
        await ctx.respond("⚠️ 同じサーバー内のテキストチャンネルを指定してください。", ephemeral=True)
        return

    primary_id = int(config("REQBOT_WATCH_CHANNEL"))
    if target.id == primary_id:
        await ctx.respond(
            f"ℹ️ {target.mention} は既にプライマリ監視チャンネル (`REQBOT_WATCH_CHANNEL`) として設定されています。",
            ephemeral=True,
        )
        return

    try:
        added, channels = await asyncio.to_thread(
            guild_store.add_request_channel, ctx.guild.id, target.id
        )
    except Exception as err:
        logger.error("リクエストチャンネルの追加に失敗しました: %s", err)
        await ctx.respond(f"⚠️ チャンネルの追加に失敗しました: {err}", ephemeral=True)
        return

    warn = _missing_bot_perms_warning(target, require_embed=True, require_history=True)
    if added:
        await ctx.respond(
            f"✅ {target.mention} をリクエスト受付チャンネルに追加しました。（追加チャンネル数: {len(channels)}件）{warn}",
            ephemeral=True,
        )
    else:
        await ctx.respond(
            f"ℹ️ {target.mention} は既に追加リクエストチャンネルに登録されています。{warn}",
            ephemeral=True,
        )


@request_channel_group.command(name="remove", description="追加されたリクエスト受付チャンネルを解除します")
async def request_channel_remove(
    ctx: discord.ApplicationContext,
    channel: discord.Option(
        discord.TextChannel,
        "解除するテキストチャンネル（省略時はこのチャンネル）",
        required=False,
    ) = None,
):
    if not _is_guild_admin(ctx):
        await ctx.respond("⚠️ このコマンドはサーバー管理者のみ実行できます。", ephemeral=True)
        return

    target = channel or ctx.channel
    if not isinstance(target, discord.TextChannel) or target.guild.id != ctx.guild.id:
        await ctx.respond("⚠️ 同じサーバー内のテキストチャンネルを指定してください。", ephemeral=True)
        return

    primary_id = int(config("REQBOT_WATCH_CHANNEL"))
    if target.id == primary_id:
        await ctx.respond(
            "⚠️ プライマリ監視チャンネル (`REQBOT_WATCH_CHANNEL`) はこのコマンドでは解除できません。nucosen-admin 側から変更してください。",
            ephemeral=True,
        )
        return

    try:
        removed, channels = await asyncio.to_thread(
            guild_store.remove_request_channel, ctx.guild.id, target.id
        )
    except Exception as err:
        logger.error("リクエストチャンネルの削除に失敗しました: %s", err)
        await ctx.respond(f"⚠️ チャンネルの解除に失敗しました: {err}", ephemeral=True)
        return

    if removed:
        await ctx.respond(
            f"✅ {target.mention} を追加リクエスト受付チャンネルから解除しました。（残り追加チャンネル数: {len(channels)}件）",
            ephemeral=True,
        )
    else:
        await ctx.respond(
            f"ℹ️ {target.mention} は追加リクエスト受付チャンネルに登録されていません。",
            ephemeral=True,
        )


@request_channel_group.command(name="list", description="現在のリクエスト受付チャンネル一覧を表示します")
async def request_channel_list(ctx: discord.ApplicationContext):
    if not _is_guild_admin(ctx):
        await ctx.respond("⚠️ このコマンドはサーバー管理者のみ実行できます。", ephemeral=True)
        return

    await asyncio.to_thread(guild_store.refresh, True)
    settings = guild_store.get_guild_settings(ctx.guild.id)
    primary_id = str(config("REQBOT_WATCH_CHANNEL"))

    embed = discord.Embed(title="📥 リクエスト受付チャンネル一覧", color=discord.Color.blue())
    primary_ch = ctx.guild.get_channel(int(primary_id)) if primary_id.isdigit() else None
    primary_text = f"{primary_ch.mention} (`{primary_id}`)" if primary_ch else f"<#{primary_id}> (`{primary_id}`)"
    embed.add_field(name="プライマリ監視チャンネル (環境変数)", value=primary_text, inline=False)

    extra_ids = settings.get("extra_channels", [])
    if extra_ids:
        lines = []
        for cid in extra_ids:
            ch = ctx.guild.get_channel(int(cid))
            lines.append(f"• {ch.mention} (`{cid}`)" if ch else f"• <#{cid}> (`{cid}`)")
        embed.add_field(name="追加リクエストチャンネル（管理者設定）", value="\n".join(lines), inline=False)
    else:
        embed.add_field(name="追加リクエストチャンネル（管理者設定）", value="（なし）", inline=False)

    await ctx.respond(embed=embed, ephemeral=True)


log_config_group = client.create_group(
    "log-config",
    "Botからの一般向けログ配信設定を管理します（管理者のみ）",
    default_member_permissions=discord.Permissions(administrator=True),
    contexts={discord.InteractionContextType.guild},
)


@log_config_group.command(name="set", description="ログカテゴリの送信先チャンネル・形式・有効/無効を設定します")
async def log_config_set(
    ctx: discord.ApplicationContext,
    category: discord.Option(str, "ログカテゴリ", choices=_CATEGORY_CHOICES_WITH_ALL),
    channel: discord.Option(discord.TextChannel, "送信先テキストチャンネル"),
    format: discord.Option(str, "表示形式", choices=_FORMAT_CHOICES, required=False) = None,
    enabled: discord.Option(bool, "有効にするか（省略時は有効）", required=False) = True,
):
    if not _is_guild_admin(ctx):
        await ctx.respond("⚠️ このコマンドはサーバー管理者のみ実行できます。", ephemeral=True)
        return

    if not isinstance(channel, discord.TextChannel) or channel.guild.id != ctx.guild.id:
        await ctx.respond("⚠️ 同じサーバー内のテキストチャンネルを指定してください。", ephemeral=True)
        return

    try:
        routes = await asyncio.to_thread(
            guild_store.set_log_route,
            ctx.guild.id,
            category,
            channel_id=str(channel.id),
            enabled=bool(enabled),
            fmt=format,
        )
    except Exception as err:
        await ctx.respond(f"⚠️ ログ設定の更新に失敗しました: {err}", ephemeral=True)
        return

    sample_fmt = routes.get("videoinfo" if category == "all" else category, {}).get("format", "text")
    warn = _missing_bot_perms_warning(channel, require_embed=(sample_fmt == "embed"))
    cat_label = "すべてのカテゴリ" if category == "all" else LOG_CATEGORIES.get(category, category)
    state_label = "ON" if enabled else "OFF"
    await ctx.respond(
        f"✅ **{cat_label}** の配信設定を更新しました。\n"
        f"• 状態: `{state_label}` / 送信先: {channel.mention} / 形式: `{sample_fmt}`{warn}",
        ephemeral=True,
    )


@log_config_group.command(name="toggle", description="ログカテゴリの配信を ON / OFF します")
async def log_config_toggle(
    ctx: discord.ApplicationContext,
    category: discord.Option(str, "ログカテゴリ", choices=_CATEGORY_CHOICES_WITH_ALL),
    enabled: discord.Option(bool, "有効にするか"),
):
    if not _is_guild_admin(ctx):
        await ctx.respond("⚠️ このコマンドはサーバー管理者のみ実行できます。", ephemeral=True)
        return

    try:
        await asyncio.to_thread(
            guild_store.set_log_route,
            ctx.guild.id,
            category,
            enabled=bool(enabled),
        )
    except Exception as err:
        await ctx.respond(f"⚠️ ログ設定の切替に失敗しました: {err}", ephemeral=True)
        return

    cat_label = "すべてのカテゴリ" if category == "all" else LOG_CATEGORIES.get(category, category)
    await ctx.respond(
        f"✅ **{cat_label}** のBot配信を **{'ON' if enabled else 'OFF'}** にしました。",
        ephemeral=True,
    )


@log_config_group.command(name="format", description="ログの表示形式 (text / embed) を変更します")
async def log_config_format(
    ctx: discord.ApplicationContext,
    category: discord.Option(str, "ログカテゴリ", choices=_CATEGORY_CHOICES_WITH_ALL),
    format: discord.Option(str, "表示形式", choices=_FORMAT_CHOICES),
):
    if not _is_guild_admin(ctx):
        await ctx.respond("⚠️ このコマンドはサーバー管理者のみ実行できます。", ephemeral=True)
        return

    try:
        await asyncio.to_thread(
            guild_store.set_log_route,
            ctx.guild.id,
            category,
            fmt=format,
        )
    except Exception as err:
        await ctx.respond(f"⚠️ 出力形式の更新に失敗しました: {err}", ephemeral=True)
        return

    cat_label = "すべてのカテゴリ" if category == "all" else LOG_CATEGORIES.get(category, category)
    await ctx.respond(
        f"✅ **{cat_label}** の表示形式を `{format}` に変更しました。",
        ephemeral=True,
    )


@log_config_group.command(name="template", description="動画紹介ログ (videoinfo) のテンプレートを設定または初期化します")
async def log_config_template(
    ctx: discord.ApplicationContext,
    template: discord.Option(
        str,
        "テンプレート文字列（{title},{id},{url},{length},{view},{comment},{mylist},{username}。省略または reset で初期化）",
        required=False,
    ) = None,
):
    if not _is_guild_admin(ctx):
        await ctx.respond("⚠️ このコマンドはサーバー管理者のみ実行できます。", ephemeral=True)
        return

    is_reset = template is None or template.strip().lower() in ("", "reset", "default")
    if not is_reset and len(template) > 1000:
        await ctx.respond("⚠️ テンプレートは1000文字以内で指定してください。", ephemeral=True)
        return

    try:
        await asyncio.to_thread(
            guild_store.set_log_route,
            ctx.guild.id,
            "videoinfo",
            template=None if is_reset else template,
            clear_template=is_reset,
        )
    except Exception as err:
        await ctx.respond(f"⚠️ テンプレートの更新に失敗しました: {err}", ephemeral=True)
        return

    if is_reset:
        await ctx.respond(
            f"✅ 動画紹介ログ (`videoinfo`) のテンプレートを初期値にリセットしました。\n```\n{DEFAULT_VIDEOINFO_TEMPLATE}\n```",
            ephemeral=True,
        )
    else:
        await ctx.respond(
            f"✅ 動画紹介ログ (`videoinfo`) のテンプレートを更新しました。\n```\n{template}\n```",
            ephemeral=True,
        )


@log_config_group.command(name="remove", description="ログカテゴリの配信設定を削除します")
async def log_config_remove(
    ctx: discord.ApplicationContext,
    category: discord.Option(str, "削除するログカテゴリ", choices=_CATEGORY_CHOICES_WITH_ALL),
):
    if not _is_guild_admin(ctx):
        await ctx.respond("⚠️ このコマンドはサーバー管理者のみ実行できます。", ephemeral=True)
        return

    try:
        await asyncio.to_thread(guild_store.reset_log_route, ctx.guild.id, category)
    except Exception as err:
        await ctx.respond(f"⚠️ 設定の削除に失敗しました: {err}", ephemeral=True)
        return

    cat_label = "すべてのカテゴリ" if category == "all" else LOG_CATEGORIES.get(category, category)
    await ctx.respond(f"✅ **{cat_label}** のBotログ配信設定を削除しました。", ephemeral=True)


@log_config_group.command(name="show", description="現在の一般向けログ配信設定を表示します")
async def log_config_show(ctx: discord.ApplicationContext):
    if not _is_guild_admin(ctx):
        await ctx.respond("⚠️ このコマンドはサーバー管理者のみ実行できます。", ephemeral=True)
        return

    await asyncio.to_thread(guild_store.refresh, True)
    settings = guild_store.get_guild_settings(ctx.guild.id)
    routes = settings.get("log_routes", {})

    embed = discord.Embed(
        title="📢 一般向けログ配信設定 (Bot経由)",
        description="※ broadcast 本体の Webhook 送信機能とは独立して併用できます。",
        color=discord.Color.teal(),
    )
    for key, label in LOG_CATEGORIES.items():
        cfg = routes.get(key)
        if not cfg:
            embed.add_field(name=f"{label} (`{key}`)", value="状態: `未設定 (OFF)`", inline=False)
            continue
        state = "🟢 ON" if cfg.get("enabled") else "⚪ OFF"
        cid = cfg.get("channel_id")
        ch_disp = f"<#{cid}> (`{cid}`)" if cid else "未設定"
        fmt = cfg.get("format", "text")
        lines = [f"状態: {state} | 送信先: {ch_disp} | 形式: `{fmt}`"]
        if key == "videoinfo" and cfg.get("template"):
            tpl_preview = cfg["template"] if len(cfg["template"]) <= 120 else cfg["template"][:120] + "..."
            lines.append(f"テンプレート: `{tpl_preview}`")
        embed.add_field(name=f"{label} (`{key}`)", value="\n".join(lines), inline=False)

    await ctx.respond(embed=embed, ephemeral=True)


@log_config_group.command(name="test", description="現在の設定でテスト通知を送信します")
async def log_config_test(
    ctx: discord.ApplicationContext,
    category: discord.Option(str, "テストするカテゴリ", choices=_CATEGORY_CHOICES, required=False) = "videoinfo",
):
    if not _is_guild_admin(ctx):
        await ctx.respond("⚠️ このコマンドはサーバー管理者のみ実行できます。", ephemeral=True)
        return

    await asyncio.to_thread(guild_store.refresh, True)
    settings = guild_store.get_guild_settings(ctx.guild.id)
    route = settings.get("log_routes", {}).get(category)
    if not route or not route.get("channel_id"):
        await ctx.respond(
            f"⚠️ カテゴリ `{category}` の送信先チャンネルが設定されていません。先に `/log-config set` を実行してください。",
            ephemeral=True,
        )
        return

    ch_id = int(route["channel_id"])
    channel = ctx.guild.get_channel(ch_id) or await client.fetch_channel(ch_id)
    if getattr(getattr(channel, "guild", None), "id", None) != ctx.guild.id:
        await ctx.respond("⚠️ 設定されたチャンネルがこのサーバー内に見つかりません。", ephemeral=True)
        return

    sample_payload = None
    if category == "videoinfo":
        sample_payload = {
            "id": "sm9",
            "title": "【テスト通知】新・豪血寺一族 -煩悩解放 - レッツゴー！陰陽師",
            "length": "5:19",
            "view_counter": 123456,
            "comment_num": 7890,
            "mylist_counter": 456,
            "description": "テスト通知のサンプルデータです。",
            "user_nickname": "テスト投稿者",
            "thumbnail_url": "https://nicovideo.cdn.nimg.jp/thumbnails/9/9",
            "url": "https://nico.ms/sm9",
        }
        sample_msg = (
            "再生中:【テスト通知】新・豪血寺一族 -煩悩解放 - レッツゴー！陰陽師\n"
            "https://nico.ms/sm9 #sm9\n"
            "再生時間:5:19 再生数:123456 コメント:7890 マイリスト:456"
        )
    else:
        sample_msg = f"【テスト通知】カテゴリ `{category}` ({LOG_CATEGORIES.get(category, category)}) の配信テストです。"

    try:
        send_kwargs = build_notification_send_kwargs(category, sample_msg, sample_payload, route, discord)
        await channel.send(**send_kwargs)
    except Exception as err:
        await ctx.respond(f"⚠️ テスト通知の送信に失敗しました: {err}", ephemeral=True)
        return

    await ctx.respond(f"✅ {channel.mention} に `{category}` のテスト通知を送信しました。", ephemeral=True)
