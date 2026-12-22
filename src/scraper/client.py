"""Twitter API 客户端。

封装 TwitterAPI.io 的 HTTP 调用，包含重试策略和错误处理。
"""

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from functools import partial
from typing import Any, TypeVar

import httpx
from returns.result import Failure, Result, Success

from src.config import get_settings
from src.scraper.circuit_breaker import CircuitBreaker

logger = logging.getLogger(__name__)

_T = TypeVar("_T")


def _convert_twitterapi_date_to_iso(date_str: str | None) -> str | None:
    """转换 TwitterAPI.io 日期格式为 ISO 8601 格式。

    TwitterAPI.io 格式: "Fri Feb 06 09:31:48 +0000 2026"
    标准 ISO 8601 格式: "2026-02-06T09:31:48.000Z"

    Args:
        date_str: TwitterAPI.io 日期字符串

    Returns:
        str | None: ISO 8601 格式的日期字符串，输入为 None 时返回 None
    """
    if not date_str:
        return None

    try:
        # TwitterAPI.io 格式: "Fri Feb 06 09:31:48 +0000 2026"
        # 使用 datetime.strptime 解析
        dt = datetime.strptime(date_str, "%a %b %d %H:%M:%S %z %Y")
        # 转换为 ISO 8601 格式
        return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    except (ValueError, TypeError) as e:
        logger.warning(f"日期转换失败: {date_str} - {e}")
        return date_str  # 返回原始字符串


def _extract_media_from_tweet_obj(tweet_obj: dict[str, Any]) -> list[dict[str, Any]]:
    """从 TwitterAPI.io 推文对象中提取媒体数据。

    支持多种 TwitterAPI.io 媒体字段格式：
    - tweet.media (直接媒体数组)
    - tweet.extendedEntities.media (扩展实体中的媒体)

    Args:
        tweet_obj: TwitterAPI.io 推文对象

    Returns:
        list[dict]: 标准化的媒体字典列表，每个包含 media_key, type, url 等字段
    """
    if not isinstance(tweet_obj, dict):
        return []

    # 尝试多种路径获取媒体数组
    media_list: list[dict[str, Any]] = []

    # 路径 1: tweet.media (TwitterAPI.io 常见格式)
    raw_media = tweet_obj.get("media")
    if isinstance(raw_media, dict):
        # 有时 media 是一个包含 photos/videos 等子键的字典
        for key in ("photos", "videos", "all"):
            items = raw_media.get(key)
            if isinstance(items, list):
                media_list.extend(items)
        # 如果子键都不存在，可能是 {media_key: ...} 格式，跳过
    elif isinstance(raw_media, list):
        media_list.extend(raw_media)

    # 路径 2: tweet.extendedEntities.media
    if not media_list:
        extended = tweet_obj.get("extendedEntities")
        if isinstance(extended, dict):
            ext_media = extended.get("media")
            if isinstance(ext_media, list):
                media_list.extend(ext_media)

    if not media_list:
        return []

    result: list[dict[str, Any]] = []
    for idx, m in enumerate(media_list):
        if not isinstance(m, dict):
            continue

        # 提取 media_key：优先使用 media_key，其次 id_str，最后用索引生成
        media_key = (
            m.get("media_key")
            or m.get("id_str")
            or str(m.get("id", f"media_{idx}"))
        )

        # 提取 URL：优先 media_url_https，其次 url
        url = m.get("media_url_https") or m.get("url")

        # 提取尺寸
        width = m.get("width")
        height = m.get("height")
        if width is None and isinstance(m.get("sizes"), dict):
            large = m["sizes"].get("large", {})
            width = large.get("w")
            height = large.get("h")

        result.append({
            "media_key": str(media_key),
            "type": m.get("type", "photo"),
            "url": url,
            "preview_image_url": m.get("preview_image_url"),
            "width": width,
            "height": height,
            "alt_text": m.get("alt_text"),
        })

    return result


def _extract_full_text(tweet_obj: dict[str, Any]) -> str | None:
    """从推文对象中提取最完整的文本。

    TwitterAPI.io 可能在不同字段中提供完整文本：
    - note_tweet.text: X Premium 长推文（>280 字符）
    - full_text: 部分 API 格式使用此字段替代 text
    - text: 标准字段（嵌套推文中可能被截断）

    Args:
        tweet_obj: TwitterAPI.io 推文对象

    Returns:
        str | None: 最完整的文本，或 None
    """
    if not isinstance(tweet_obj, dict):
        return None

    candidates: list[str] = []

    # 优先级 1: note_tweet（X Premium 长推文）
    note_tweet = tweet_obj.get("note_tweet")
    if isinstance(note_tweet, dict):
        note_text = note_tweet.get("text")
        if note_text and isinstance(note_text, str):
            candidates.append(note_text)

    # 优先级 2: full_text 字段
    full_text = tweet_obj.get("full_text")
    if full_text and isinstance(full_text, str):
        candidates.append(full_text)

    # 优先级 3: 标准 text 字段
    text = tweet_obj.get("text")
    if text and isinstance(text, str):
        candidates.append(text)

    if not candidates:
        return None

    # 返回最长的候选文本（最可能是完整版本）
    return max(candidates, key=len)


def _normalize_tweetapi_profile(
    user: dict[str, Any], *, minimal: bool = False
) -> dict[str, Any]:
    """把 TweetAPI 用户对象归一成 ``XUserProfile.from_api_response`` 读取的旧 camelCase 键。

    ``XUserProfile.from_api_response`` 仍按旧字段名读取（领域模型不改），所以供应商
    字段差异只在这里消化。已经是旧 camelCase 形状的对象原样返回（旧 fixture 参照）。
    """
    if not isinstance(user, dict):
        return {}

    # 旧 TwitterAPI.io 形状（或已归一化）：原样返回；minimal 时只保留改名需要的键。
    if "userName" in user or "followers" in user:
        if not minimal:
            return user
        keep = ("id", "userName", "name", "profilePicture", "isBlueVerified", "verifiedType")
        return {key: user[key] for key in keep if key in user}

    raw_id = user.get("id")
    normalized: dict[str, Any] = {
        "id": str(raw_id) if raw_id is not None else "",
        "userName": user.get("username") or "",
        "name": user.get("name"),
        "profilePicture": user.get("avatar") or user.get("profilePicture"),
        "coverPicture": user.get("banner") or user.get("coverPicture"),
        "description": user.get("bio") or user.get("description"),
        "location": user.get("location"),
        "followers": user.get("followerCount"),
        "following": user.get("followingCount"),
        "statusesCount": user.get("tweetCount"),
        "favouritesCount": (
            user.get("favoritesCount")
            if user.get("favoritesCount") is not None
            else user.get("favouritesCount")
        ),
        "mediaCount": user.get("mediaCount"),
        "createdAt": user.get("createdAt"),
        "isBlueVerified": user.get("isBlueVerified", False),
        "verifiedType": user.get("verifiedType"),
        "isAutomated": user.get("isAutomated", False),
        "possiblySensitive": user.get("possiblySensitive", False),
        "pinnedTweetIds": user.get("pinnedTweetIds"),
        "unavailable": user.get("isUnavailable", user.get("unavailable", False)),
        "unavailableReason": user.get("unavailableReason"),
    }
    if minimal:
        keep = ("id", "userName", "name", "profilePicture", "isBlueVerified", "verifiedType")
        return {key: normalized.get(key) for key in keep}
    return normalized


def _normalize_tweetapi_media(media_list: Any) -> list[dict[str, Any]]:
    """把 TweetAPI media 数组映射成内部 ``includes.media`` 形状。"""
    if not isinstance(media_list, list):
        return []
    result: list[dict[str, Any]] = []
    for media in media_list:
        if not isinstance(media, dict):
            continue
        media_key = media.get("key") or media.get("media_key")
        if media_key is None:
            continue
        result.append({
            "media_key": str(media_key),
            "type": media.get("type", "photo"),
            "url": media.get("url"),
            "preview_image_url": media.get("thumbnailUrl") or media.get("preview_image_url"),
            "width": media.get("width"),
            "height": media.get("height"),
            "alt_text": media.get("altText") or media.get("alt_text"),
        })
    return result


def _is_tweetapi_response(response_data: dict[str, Any]) -> bool:
    """判断响应是否为新 TweetAPI 形状（``data`` 是推文数组）。"""
    data = response_data.get("data")
    if not isinstance(data, list):
        return False
    if isinstance(response_data.get("pagination"), dict):
        return True
    for tweet in data:
        if isinstance(tweet, dict) and (
            "createdAt" in tweet
            or "author" in tweet
            or "quotedTweet" in tweet
            or "retweetedTweet" in tweet
            or "replyTo" in tweet
        ):
            return True
    return False


def _extract_tweetapi_users(payload: Any) -> list[dict[str, Any]]:
    """从 TweetAPI 用户响应里取出用户数组（兼容 data / users 两种外包装）。"""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("users", "results"):
            found = data.get(key)
            if isinstance(found, list):
                return [item for item in found if isinstance(item, dict)]
    for key in ("users", "results"):
        found = payload.get(key)
        if isinstance(found, list):
            return [item for item in found if isinstance(item, dict)]
    return []


def _convert_tweetapi_response(response_data: dict[str, Any]) -> dict[str, Any]:
    """把 TweetAPI 推文响应转成内部标准形状 ``data`` / ``includes`` / ``next_cursor``。"""
    tweets_array = response_data.get("data", [])
    if not isinstance(tweets_array, list):
        tweets_array = []

    tweets_data: list[dict[str, Any]] = []
    users_map: dict[str, dict[str, Any]] = {}
    all_media: list[dict[str, Any]] = []

    for tweet in tweets_array:
        if not isinstance(tweet, dict):
            continue

        raw_id = tweet.get("id")
        standard_tweet: dict[str, Any] = {
            "id": str(raw_id) if raw_id is not None else None,
            "text": tweet.get("text") or "",
            "created_at": tweet.get("createdAt") or tweet.get("created_at"),
        }

        # 引用关系：优先级 retweeted > quoted > replied_to（沿用旧适配层语义）
        referenced_tweets: list[dict[str, Any]] = []
        referenced_text: str | None = None
        referenced_media: list[dict[str, Any]] | None = None
        referenced_author_username: str | None = None

        retweeted = tweet.get("retweetedTweet")
        quoted = tweet.get("quotedTweet")
        reply_to = tweet.get("replyTo")
        nested: dict[str, Any] | None = None
        reference_type: str | None = None
        if isinstance(retweeted, dict) and retweeted.get("id") is not None:
            nested, reference_type = retweeted, "retweeted"
        elif isinstance(quoted, dict) and quoted.get("id") is not None:
            nested, reference_type = quoted, "quoted"
        else:
            reply_id = None
            if isinstance(reply_to, dict):
                reply_id = reply_to.get("tweetId") or reply_to.get("id")
            elif isinstance(reply_to, str):
                reply_id = reply_to
            if reply_id is not None:
                referenced_tweets.append({"type": "replied_to", "id": str(reply_id)})

        if nested is not None and reference_type is not None:
            referenced_tweets.append({"type": reference_type, "id": str(nested["id"])})
            referenced_text = nested.get("text")
            nested_media = _normalize_tweetapi_media(nested.get("media"))
            if nested_media:
                referenced_media = nested_media
            nested_author = nested.get("author")
            if isinstance(nested_author, dict):
                referenced_author_username = nested_author.get("username")

        if referenced_tweets:
            standard_tweet["referenced_tweets"] = referenced_tweets
        if referenced_text:
            standard_tweet["referenced_tweet_text"] = referenced_text
        if referenced_media:
            standard_tweet["referenced_tweet_media"] = referenced_media
        if referenced_author_username:
            standard_tweet["referenced_tweet_author_username"] = referenced_author_username

        # 媒体
        main_media = _normalize_tweetapi_media(tweet.get("media"))
        if main_media:
            standard_tweet["attachments"] = {
                "media_keys": [m["media_key"] for m in main_media]
            }
            all_media.extend(main_media)

        # 作者
        author = tweet.get("author")
        if isinstance(author, dict) and author.get("id") is not None:
            author_id = str(author["id"])
            standard_tweet["author_id"] = author_id
            users_map[author_id] = {
                "id": author_id,
                "username": author.get("username"),
                "name": author.get("name"),
                "numeric_id": author_id,
            }

        # Article 预览（零成本 Article 识别）；没有 article 时不写入该键
        article = tweet.get("article")
        if isinstance(article, dict):
            standard_tweet["article"] = {
                "title": article.get("title"),
                "preview_text": article.get("previewText"),
                "cover_media_img_url": article.get("coverImageUrl"),
            }

        tweets_data.append(standard_tweet)

    standard_response: dict[str, Any] = {"data": tweets_data}
    includes: dict[str, Any] = {}
    if users_map:
        includes["users"] = list(users_map.values())
    if all_media:
        includes["media"] = all_media
    if includes:
        standard_response["includes"] = includes

    pagination = response_data.get("pagination")
    next_cursor = pagination.get("nextCursor") if isinstance(pagination, dict) else None
    if not next_cursor:
        next_cursor = response_data.get("next_cursor")
    if next_cursor:
        standard_response["next_cursor"] = next_cursor

    logger.info(f"TweetAPI 转换完成：{len(tweets_data)} 条推文")
    return standard_response


def _convert_twitterapi_response(response_data: dict[str, Any]) -> dict[str, Any]:
    """Convert a TwitterAPI.io response to the internal Twitter v2 shape."""
    if _is_tweetapi_response(response_data):
        return _convert_tweetapi_response(response_data)

    tweets_array = None

    # 检查是否是 TwitterAPI.io 嵌套格式
    if "data" in response_data and isinstance(response_data.get("data"), dict):
        inner_data = response_data.get("data", {})
        if "tweets" in inner_data:
            tweets_array = inner_data.get("tweets", [])
            logger.info("检测到 TwitterAPI.io 嵌套响应格式 (data.tweets)")
    # 检查是否是 TwitterAPI.io 直接格式
    elif "tweets" in response_data:
        tweets_array = response_data.get("tweets", [])
        logger.info("检测到 TwitterAPI.io 直接响应格式 (tweets)")

    # 提取分页游标（在转换之前，从原始响应中获取）
    raw_next_cursor = None
    if "data" in response_data and isinstance(response_data.get("data"), dict):
        raw_next_cursor = response_data["data"].get("next_cursor")
    if raw_next_cursor is None:
        raw_next_cursor = response_data.get("next_cursor")

    if tweets_array is None:
        # 可能已经是标准格式
        logger.debug(f"响应格式（未检测到 tweets 字段）: {str(response_data)[:200]}")
        return response_data

    # 转换 TwitterAPI.io 格式为标准 Twitter API v2 格式
    tweets_data = []
    users_map = {}
    all_media: list[dict[str, Any]] = []  # 收集所有媒体

    for tweet in tweets_array:
        # 从 tweet 中提取基本信息
        tweet_id = tweet.get("id")
        tweet_text = _extract_full_text(tweet) or tweet.get("text", "")
        created_at_raw = tweet.get("createdAt")

        # 转换日期格式：TwitterAPI.io -> ISO 8601
        created_at_iso = _convert_twitterapi_date_to_iso(created_at_raw)

        # 从 TwitterAPI.io 字段构建 referenced_tweets（Twitter v2 格式）
        # 优先级：retweeted > quoted > replied_to
        referenced_tweets = []
        retweeted_tweet_obj = tweet.get("retweeted_tweet")
        quoted_tweet_obj = tweet.get("quoted_tweet")

        # 被引用推文的完整文本、媒体和原作者
        referenced_tweet_text = None
        referenced_tweet_media = None
        referenced_tweet_author_username = None

        if isinstance(retweeted_tweet_obj, dict) and retweeted_tweet_obj.get("id"):
            referenced_tweets.append({
                "type": "retweeted",
                "id": str(retweeted_tweet_obj["id"]),
            })
            # 提取原推的完整文本（优先使用 full_text/note_tweet）
            referenced_tweet_text = _extract_full_text(retweeted_tweet_obj)
            # 提取原推的媒体
            referenced_tweet_media = _extract_media_from_tweet_obj(retweeted_tweet_obj)
            # 提取原推的作者用户名
            rt_author = retweeted_tweet_obj.get("author")
            if isinstance(rt_author, dict):
                referenced_tweet_author_username = rt_author.get("userName")
        elif isinstance(quoted_tweet_obj, dict) and quoted_tweet_obj.get("id"):
            referenced_tweets.append({
                "type": "quoted",
                "id": str(quoted_tweet_obj["id"]),
            })
            # 提取被引用推文的完整文本（优先使用 full_text/note_tweet）
            referenced_tweet_text = _extract_full_text(quoted_tweet_obj)
            # 提取被引用推文的媒体
            referenced_tweet_media = _extract_media_from_tweet_obj(quoted_tweet_obj)
            # 提取被引用推文的作者用户名
            qt_author = quoted_tweet_obj.get("author")
            if isinstance(qt_author, dict):
                referenced_tweet_author_username = qt_author.get("userName")
        elif tweet.get("isReply") and tweet.get("inReplyToId"):
            referenced_tweets.append({
                "type": "replied_to",
                "id": str(tweet["inReplyToId"]),
            })

        # 截断检测：嵌套推文文本可能被 API 截断
        if referenced_tweet_text and len(referenced_tweet_text) < 300:
            stripped = referenced_tweet_text.rstrip()
            if stripped.endswith("\u2026") or stripped.endswith("..."):
                logger.warning(
                    "嵌套推文文本疑似被截断 (%d chars), tweet_id=%s: '...%s'",
                    len(referenced_tweet_text),
                    tweet_id,
                    stripped[-40:],
                )

        standard_tweet: dict[str, Any] = {
            "id": tweet_id,
            "text": tweet_text,
            "created_at": created_at_iso,
        }
        if referenced_tweets:
            standard_tweet["referenced_tweets"] = referenced_tweets
        if referenced_tweet_text:
            standard_tweet["referenced_tweet_text"] = referenced_tweet_text
        if referenced_tweet_media:
            standard_tweet["referenced_tweet_media"] = referenced_tweet_media
        if referenced_tweet_author_username:
            standard_tweet["referenced_tweet_author_username"] = referenced_tweet_author_username

        # 提取主推文的媒体
        main_media = _extract_media_from_tweet_obj(tweet)
        if main_media:
            media_keys = [m["media_key"] for m in main_media]
            standard_tweet["attachments"] = {"media_keys": media_keys}
            all_media.extend(main_media)

        # 提取 author 信息
        author_obj = tweet.get("author")
        if isinstance(author_obj, dict):
            author_id_val = str(author_obj.get("id") or author_obj.get("userName", ""))
            if author_id_val:
                standard_tweet["author_id"] = author_id_val
                users_map[author_id_val] = {
                    "username": author_obj.get("userName"),
                    "name": author_obj.get("name"),
                    "numeric_id": str(author_obj.get("id")) if author_obj.get("id") else None,
                }

        # 保留 article 字段（用于零成本 Article 检测）
        article_obj = tweet.get("article")
        if article_obj and isinstance(article_obj, dict):
            standard_tweet["article"] = article_obj

        tweets_data.append(standard_tweet)

    # 构造标准响应格式
    standard_response: dict[str, Any] = {"data": tweets_data}
    includes: dict[str, Any] = {}
    if users_map:
        includes["users"] = [
            {
                "id": uid,
                "username": info["username"],
                "name": info["name"],
                "numeric_id": info.get("numeric_id"),
            }
            for uid, info in users_map.items()
        ]
    if all_media:
        includes["media"] = all_media
    if includes:
        standard_response["includes"] = includes

    # 保留分页游标到标准响应中
    if raw_next_cursor:
        standard_response["next_cursor"] = raw_next_cursor

    logger.info(f"转换完成：{len(tweets_data)} 条推文")
    logger.debug(f"第一条推文: {str(tweets_data[0]) if tweets_data else 'N/A'}")
    return standard_response


class TwitterClientError(Exception):
    """Twitter API 客户端错误。

    表示客户端操作失败的基本异常类。
    """

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        *,
        category: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        """初始化错误。

        Args:
            message: 错误消息
            status_code: HTTP 状态码（如果有）
            category: 错误分类（auth / quota_exhausted / subscription_inactive /
                rate_limited / search_busy / invalid_request / not_found /
                server_error / timeout / network_error / data_error）
            retry_after: 供应商 Retry-After 秒数（如果有）
        """
        self.message = message
        self.status_code = status_code
        self.category = category
        self.retry_after = retry_after
        super().__init__(message)


# 进程级熔断器单例（所有 TwitterClient 实例共享）
_circuit_breaker = CircuitBreaker(
    name="TwitterAPI.io",
    failure_threshold=5,
    recovery_timeout=60.0,
)


def get_twitter_circuit_breaker() -> CircuitBreaker:
    """获取 Twitter API 熔断器实例（供外部监控/状态查询使用）。"""
    return _circuit_breaker


class TwitterClient:
    """Twitter API 客户端。

    提供异步 HTTP 调用接口，支持指数退避重试策略和熔断保护。
    """

    # 默认配置
    DEFAULT_MAX_RETRIES = 5
    DEFAULT_BASE_DELAY = 1.0  # 秒
    DEFAULT_MAX_DELAY = 60.0  # 秒
    DEFAULT_TIMEOUT = 30.0  # 秒

    # 不应重试的状态码
    NON_RETRYABLE_STATUS_CODES = {401, 403, 404, 422}

    # username -> numeric user id 的进程内缓存（仅实例级，不落盘）
    _USER_ID_CACHE_TTL_SECONDS = 3600

    def __init__(
        self,
        max_retries: int = DEFAULT_MAX_RETRIES,
        base_delay: float = DEFAULT_BASE_DELAY,
        max_delay: float = DEFAULT_MAX_DELAY,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        """初始化客户端。

        Args:
            max_retries: 最大重试次数（不包括初始调用）
            base_delay: 基础延迟时间（秒），用于指数退避
            max_delay: 最大延迟时间（秒）
            timeout: 请求超时时间（秒）
        """
        self._settings = get_settings()
        self._base_url = self._settings.twitter_base_url
        self._api_key = self._settings.twitter_api_key
        self._max_retries = max_retries
        self._base_delay = base_delay
        self._max_delay = max_delay
        self._timeout = timeout
        self._client: httpx.AsyncClient | None = None
        self._user_id_cache: dict[str, tuple[str, float]] = {}

    async def __aenter__(self) -> "TwitterClient":
        """进入上下文管理器。"""
        self._ensure_client()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:  # type: ignore
        """退出上下文管理器。"""
        await self.close()

    def _ensure_client(self) -> None:
        """确保 HTTP 客户端已初始化。"""
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                headers={
                    "X-API-Key": self._api_key,
                    "Content-Type": "application/json",
                },
                timeout=self._timeout,
            )

    async def close(self) -> None:
        """关闭 HTTP 客户端。"""
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @staticmethod
    def _extract_error_code(response: httpx.Response) -> str | None:
        """从错误响应 body 读取 TweetAPI 的 ``code``（没有则 None）。"""
        try:
            body = response.json()
        except Exception:
            return None
        if not isinstance(body, dict):
            return None
        candidates: list[Any] = [body.get("code"), body.get("errorCode")]
        error = body.get("error")
        if isinstance(error, dict):
            candidates.extend([error.get("code"), error.get("errorCode")])
        elif isinstance(error, str):
            candidates.append(error)
        for candidate in candidates:
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip().upper()
        return None

    @staticmethod
    def _parse_retry_after(response: httpx.Response) -> float | None:
        """解析 Retry-After（只接受正数秒）；无法解析时返回 None 用原退避。"""
        try:
            raw = response.headers.get("Retry-After")
        except Exception:
            return None
        if raw is None:
            return None
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    def _classify_http_error(
        self,
        status_code: int,
        code: str | None,
    ) -> tuple[str, bool, str]:
        """返回 ``(category, retryable, message)``；错误分流唯一分类表。"""
        normalized = (code or "").upper()

        if status_code in (401, 403):
            return (
                "auth",
                False,
                f"API 错误 {status_code}: 凭证无效 - 请检查 TweetAPI API Key"
                "（TWITTER_API_KEY / X-API-Key）",
            )
        if status_code == 404:
            return ("not_found", False, "API 错误 404: 资源未找到")
        if status_code in (400, 409, 422):
            suffix = f"（{normalized}）" if normalized else ""
            return (
                "invalid_request",
                False,
                f"API 错误 {status_code}: 请求非法 - 请检查请求参数{suffix}",
            )
        if status_code == 429:
            if normalized in {"QUOTA_EXHAUSTED", "API_KEY_QUOTA_EXHAUSTED"}:
                return (
                    "quota_exhausted",
                    False,
                    f"API 错误 429: 额度已耗尽（{normalized}）- "
                    "请前往 TweetAPI 控制台充值或检查套餐",
                )
            if normalized == "SUBSCRIPTION_INACTIVE":
                return (
                    "subscription_inactive",
                    False,
                    f"API 错误 429: 订阅已失效或未生效（{normalized}）- "
                    "请检查 TweetAPI 套餐/订阅",
                )
            return (
                "rate_limited",
                True,
                f"API 错误 429: 请求过于频繁（{normalized or 'RATE_LIMITED'}）- 请稍后重试",
            )
        if status_code == 503 and normalized in {"SEARCH_BUSY", "SEARCH_UNAVAILABLE"}:
            return (
                "search_busy",
                True,
                f"API 错误 503: 搜索繁忙（{normalized}）- 请稍后重试",
            )
        if status_code >= 500:
            return (
                "server_error",
                True,
                f"API 错误 {status_code}: {self._get_error_message(status_code)}",
            )
        return (
            "invalid_request",
            False,
            f"API 错误 {status_code}: {self._get_error_message(status_code)}",
        )

    async def _request_with_retry(
        self,
        do_request: Callable[[], Awaitable[httpx.Response]],
        on_success: Callable[[httpx.Response], Result[_T, TwitterClientError]],
        *,
        max_retries: int,
        log_label: str,
    ) -> Result[_T, TwitterClientError]:
        """Execute one HTTP request with bounded retry policy.

        新的分类表：401/403 凭证、429 额度/订阅永久失败不重试；429 临时限流与
        503 搜索繁忙按 Retry-After 有界重试；其它 5xx/超时/网络错误沿用原指数退避。
        """
        retry_count = 0
        current_delay = self._base_delay

        while True:
            try:
                response = await do_request()
                status_code = response.status_code

                if status_code == 200:
                    return on_success(response)

                code = self._extract_error_code(response)
                retry_after = self._parse_retry_after(response)
                category, retryable, message = self._classify_http_error(
                    status_code, code
                )

                if not retryable:
                    return Failure(
                        TwitterClientError(
                            message,
                            status_code=status_code,
                            category=category,
                        )
                    )

                if retry_count >= max_retries:
                    return Failure(
                        TwitterClientError(
                            f"API 错误 {status_code}: 已达到最大重试次数",
                            status_code=status_code,
                            category=category,
                            retry_after=retry_after,
                        )
                    )

                delay = retry_after if retry_after is not None else current_delay
                logger.warning(
                    "%s 请求失败 (状态码: %s, code: %s, category: %s), "
                    "%.1f秒后重试 (%d/%d)",
                    log_label,
                    status_code,
                    code,
                    category,
                    delay,
                    retry_count + 1,
                    max_retries,
                )
                await asyncio.sleep(delay)
                if retry_after is None:
                    current_delay = min(current_delay * 2, self._max_delay)
                retry_count += 1

            except httpx.TimeoutException as e:
                if retry_count >= max_retries:
                    return Failure(
                        TwitterClientError(f"请求超时: {e}", category="timeout")
                    )
                await asyncio.sleep(current_delay)
                current_delay = min(current_delay * 2, self._max_delay)
                retry_count += 1

            except httpx.NetworkError as e:
                if retry_count >= max_retries:
                    return Failure(
                        TwitterClientError(f"网络错误: {e}", category="network_error")
                    )
                await asyncio.sleep(current_delay)
                current_delay = min(current_delay * 2, self._max_delay)
                retry_count += 1

            except Exception as e:
                logger.exception("%s 未预期的错误: %s", log_label, e)
                return Failure(TwitterClientError(f"未预期的错误: {e}"))

    async def _resolve_user_id(
        self, username: str
    ) -> Result[str, TwitterClientError]:
        """把用户名解析成 TweetAPI 时间线要求的数字 user id。

        实例级进程内缓存（TTL 3600s，仅缓存 username → numeric id，不落盘）。
        失败原样冒泡并保留 status_code（404 供改名检测使用）。
        """
        key = username.strip().lower()
        now = time.monotonic()
        cached = self._user_id_cache.get(key)
        if cached is not None and cached[1] > now:
            return Success(cached[0])

        self._ensure_client()
        assert self._client is not None
        http_client = self._client

        def on_success(
            response: httpx.Response,
        ) -> Result[str, TwitterClientError]:
            try:
                response_data = response.json()
            except Exception as exc:
                return Failure(
                    TwitterClientError(
                        f"响应处理失败: {exc}", category="data_error"
                    )
                )
            if not isinstance(response_data, dict):
                return Failure(
                    TwitterClientError("响应格式错误: 期望 dict", category="data_error")
                )
            data = response_data.get("data")
            user_id = data.get("id") if isinstance(data, dict) else None
            if user_id is None:
                user_id = response_data.get("id")
            if user_id is None or str(user_id).strip() == "":
                return Failure(
                    TwitterClientError(
                        "用户档案响应缺少 data.id", category="data_error"
                    )
                )
            return Success(str(user_id))

        result = await self._request_with_retry(
            lambda: http_client.get(
                "/user/by-username", params={"username": username}
            ),
            on_success,
            max_retries=self._max_retries,
            log_label="resolve_user_id",
        )
        if isinstance(result, Success):
            self._user_id_cache[key] = (
                result.unwrap(),
                time.monotonic() + self._USER_ID_CACHE_TTL_SECONDS,
            )
        return result

    async def fetch_user_tweets(
        self,
        username: str,
        *,
        cursor: str | None = None,
    ) -> Result[dict[str, Any], TwitterClientError]:
        """获取指定用户的推文列表。

        Args:
            username: Twitter 用户名（不带 @ 符号）
            cursor: 分页游标（用于获取下一页，首页传 None）

        Returns:
            Result[dict, TwitterClientError]:
                Success: 包含推文数据的字典，可能含 next_cursor 字段
                Failure: TwitterClientError 错误信息
        """
        # 验证输入
        if not username or not username.strip():
            return Failure(
                TwitterClientError("用户名不能为空")
            )

        # TweetAPI 时间线只接受数字 userId，先解析（同实例内 TTL 缓存）
        resolved = await self._resolve_user_id(username)
        if isinstance(resolved, Failure):
            return resolved
        user_id = resolved.unwrap()

        params: dict[str, Any] = {"userId": user_id}

        if cursor:
            params["cursor"] = cursor

        # 确保客户端已初始化
        self._ensure_client()
        assert self._client is not None

        # 执行带重试的请求
        return await self._fetch_with_retry(
            "/user/tweets-and-replies",
            params=params,
        )

    async def fetch_user_tweets_paginated(
        self,
        username: str,
        *,
        max_pages: int = 10,
        page_delay: float = 1.0,
    ) -> AsyncIterator[dict[str, Any]]:
        """逐页迭代获取用户推文。

        使用 cursor 分页机制，每次 yield 一页的标准化响应数据。
        页间自动插入延迟以避免触发 API 限流。

        Args:
            username: Twitter 用户名
            max_pages: 最大页数（安全上限，防止无限循环）
            page_delay: 页间延迟秒数

        Yields:
            dict: 每页的标准化响应数据（包含 data, includes, 可能含 next_cursor）
        """
        cursor = None
        for page in range(max_pages):
            result = await self.fetch_user_tweets(
                username, cursor=cursor,
            )
            if isinstance(result, Failure):
                logger.error(
                    "分页获取失败 (page=%d): %s",
                    page, result.failure().message,
                )
                return

            page_data = result.unwrap()
            yield page_data

            # 检查是否有下一页
            next_cursor = page_data.get("next_cursor")
            if not next_cursor:
                logger.info("用户 %s 分页完成，共 %d 页", username, page + 1)
                return
            cursor = next_cursor

            # 页间延迟
            if page < max_pages - 1:
                await asyncio.sleep(page_delay)

        logger.warning(
            "用户 %s 达到最大页数限制 %d，停止分页", username, max_pages,
        )

    async def search_tweets_incremental(
        self,
        query: str,
        *,
        cursor: str | None = None,
    ) -> Result[dict[str, Any], TwitterClientError]:
        """按查询串增量搜索推文（TweetAPI /search 端点）。

        Args:
            query: 已由 GroupPlanner 构造并通过白名单断言的查询串
            cursor: 分页游标（首页传 None）

        Returns:
            Result[dict, TwitterClientError]:
                Success: 经标准化后的响应（含 data / includes / next_cursor）
                Failure: TwitterClientError
        """
        if not query or not query.strip():
            return Failure(TwitterClientError("查询串不能为空"))

        params: dict[str, Any] = {"query": query, "type": "Latest"}
        if cursor:
            params["cursor"] = cursor

        self._ensure_client()
        return await self._fetch_with_retry(
            "/search",
            params=params,
        )

    async def fetch_article(
        self,
        tweet_id: str,
    ) -> Result[dict[str, Any], TwitterClientError]:
        """获取推文关联的 X Article 内容。

        调用 TweetAPI 的 /tweet/details 端点，读取 ``data.tweet.article``，
        并适配成 ArticleFetchService 使用的旧版文章信封（contents / contentHtml）。

        Args:
            tweet_id: 推文 ID

        Returns:
            Result[dict, TwitterClientError]: 文章数据或错误
        """
        if not tweet_id:
            return Failure(TwitterClientError("tweet_id 不能为空"))

        self._ensure_client()
        assert self._client is not None
        http_client = self._client

        params = {"tweetId": tweet_id}

        def on_success(
            response: httpx.Response,
        ) -> Result[dict[str, Any], TwitterClientError]:
            response_data = response.json()
            if not isinstance(response_data, dict):
                return Failure(
                    TwitterClientError(
                        f"响应格式错误: 期望 dict，实际 {type(response_data)}"
                    )
                )
            # TweetAPI 详情形状：data.tweet.article → 旧版文章信封
            data = response_data.get("data")
            tweet = data.get("tweet") if isinstance(data, dict) else None
            if isinstance(tweet, dict):
                article = tweet.get("article")
                if not isinstance(article, dict):
                    return Success({"article": None})
                text = article.get("text")
                contents = [{"text": text}] if text else []
                return Success({
                    "article": {
                        "title": article.get("title"),
                        "preview_text": article.get("previewText"),
                        "cover_media_img_url": article.get("coverImageUrl"),
                        "contents": contents,
                        # 新 API 没有 HTML 来源；Q-05 未裁前只做空值占位，不编造
                        "contentHtml": None,
                    }
                })
            # 旧形状（以及已有测试里的参照 fixture）原样透传
            return Success(response_data)

        return await self._request_with_retry(
            lambda: http_client.get("/tweet/details", params=params),
            on_success,
            max_retries=self._max_retries,
            log_label="fetch_article",
        )

    async def fetch_user_info_by_ids(
        self,
        user_ids: list[str],
    ) -> Result[list[dict[str, Any]], TwitterClientError]:
        """根据 user_id 批量获取用户信息。

        调用 TweetAPI 的 /user/by-ids 端点，只读取最小字段（id / userName / name 等），
        用于检测用户改名（通过永久 user_id 反查最新 username）。
        完整档案绝不使用此端点（by-ids 只回稀疏数据）。

        Args:
            user_ids: 用户 ID 列表

        Returns:
            Result[list[dict], TwitterClientError]: 用户信息列表或错误
        """
        if not user_ids:
            return Failure(TwitterClientError("user_ids 不能为空"))

        self._ensure_client()
        assert self._client is not None
        http_client = self._client

        params = {"userIds": ",".join(user_ids)}

        def on_success(
            response: httpx.Response,
        ) -> Result[list[dict[str, Any]], TwitterClientError]:
            response_data = response.json()
            if not isinstance(response_data, dict):
                return Failure(
                    TwitterClientError(
                        f"响应格式错误: 期望 dict，实际 {type(response_data)}"
                    )
                )
            users = _extract_tweetapi_users(response_data)
            return Success([
                _normalize_tweetapi_profile(user, minimal=True) for user in users
            ])

        return await self._request_with_retry(
            lambda: http_client.get("/user/by-ids", params=params),
            on_success,
            max_retries=self._max_retries,
            log_label="fetch_user_info_by_ids",
        )

    async def fetch_user_info_by_username(
        self,
        username: str,
    ) -> Result[dict[str, Any], TwitterClientError]:
        """按用户名获取单个 X 账号档案。"""
        if not username or not username.strip():
            return Failure(TwitterClientError("用户名不能为空"))

        self._ensure_client()
        assert self._client is not None
        http_client = self._client

        def on_success(
            response: httpx.Response,
        ) -> Result[dict[str, Any], TwitterClientError]:
            try:
                response_data = response.json()
            except Exception as exc:
                return Failure(
                    TwitterClientError(f"响应处理失败: {exc}", category="data_error")
                )
            if not isinstance(response_data, dict):
                return Failure(
                    TwitterClientError(
                        f"响应格式错误: 期望 dict，实际 {type(response_data)}"
                    )
                )
            if response_data.get("status") not in (None, "success"):
                return Failure(
                    TwitterClientError(str(response_data.get("msg") or "用户档案查询失败"))
                )
            data = response_data.get("data")
            if not isinstance(data, dict):
                return Failure(TwitterClientError("响应格式错误: data 不是 dict"))
            normalized = _normalize_tweetapi_profile(data)
            user_id = normalized.get("id")
            if user_id and normalized.get("userName"):
                self._user_id_cache[username.strip().lower()] = (
                    str(user_id),
                    time.monotonic() + self._USER_ID_CACHE_TTL_SECONDS,
                )
            return Success(normalized)

        return await self._request_with_retry(
            lambda: http_client.get(
                "/user/by-username", params={"username": username}
            ),
            on_success,
            max_retries=self._max_retries,
            log_label="fetch_user_info_by_username",
        )

    async def fetch_user_profiles_by_usernames(
        self,
        usernames: list[str],
    ) -> Result[list[dict[str, Any]], TwitterClientError]:
        """按用户名批量获取完整档案（TweetAPI /user/by-usernames）。

        每次请求最多 100 个用户名（客户端按 100 分批并在批间合并结果）。
        某一批失败时记录日志并继续后续批次；全部失败才返回 Failure。
        """
        cleaned = [u.strip() for u in usernames if u and u.strip()]
        if not cleaned:
            return Failure(TwitterClientError("usernames 不能为空"))

        self._ensure_client()
        assert self._client is not None
        http_client = self._client

        all_users: list[dict[str, Any]] = []
        last_error: TwitterClientError | None = None

        for start in range(0, len(cleaned), 100):
            batch = cleaned[start:start + 100]

            def on_success(
                response: httpx.Response,
            ) -> Result[list[dict[str, Any]], TwitterClientError]:
                try:
                    raw = response.json()
                except Exception as exc:
                    return Failure(
                        TwitterClientError(
                            f"响应处理失败: {exc}", category="data_error"
                        )
                    )
                users = _extract_tweetapi_users(raw)
                return Success([
                    _normalize_tweetapi_profile(user) for user in users
                ])

            result = await self._request_with_retry(
                partial(
                    http_client.get,
                    "/user/by-usernames",
                    params={"usernames": ",".join(batch)},
                ),
                on_success,
                max_retries=self._max_retries,
                log_label="fetch_user_profiles_by_usernames",
            )
            if isinstance(result, Failure):
                last_error = result.failure()
                logger.warning(
                    "批量档案批次失败 (start=%d, size=%d): %s",
                    start,
                    len(batch),
                    last_error.message,
                )
                continue
            all_users.extend(result.unwrap())

        if not all_users and last_error is not None:
            return Failure(last_error)
        return Success(all_users)

    async def fetch_account_info(
        self,
    ) -> Result[dict[str, Any], TwitterClientError]:
        """查询 TweetAPI 账户用量（免费).

        调用 ``{base_url}/account/usage``（免费、不耗 API unit），成功时返回
        ``data`` 子对象（含 availableUnits / plan / payg / rateLimit）。
        重试次数比常规抓取更克制（仅 2 次），且不参与熔断器统计。
        """
        self._ensure_client()
        assert self._client is not None
        http_client = self._client

        url = f"{self._base_url.rstrip('/')}/account/usage"
        max_retries = 2

        def on_success(
            response: httpx.Response,
        ) -> Result[dict[str, Any], TwitterClientError]:
            try:
                response_data = response.json()
            except Exception as exc:
                return Failure(
                    TwitterClientError(f"响应处理失败: {exc}", category="data_error")
                )
            if not isinstance(response_data, dict):
                return Failure(
                    TwitterClientError(
                        f"响应格式错误: 期望 dict，实际 {type(response_data)}"
                    )
                )
            data = response_data.get("data")
            # 新形状返回 data 子对象；旧参照/空载荷时保持原样透传
            return Success(data if isinstance(data, dict) else response_data)

        return await self._request_with_retry(
            lambda: http_client.get(url),
            on_success,
            max_retries=max_retries,
            log_label="fetch_account_info",
        )

    async def _fetch_with_retry(
        self,
        endpoint: str,
        params: dict[str, Any],
    ) -> Result[dict[str, Any], TwitterClientError]:
        """执行带指数退避重试和熔断保护的 HTTP 请求。

        Args:
            endpoint: API 端点路径
            params: 请求参数

        Returns:
            Result[dict, TwitterClientError]: API 响应数据或错误
        """
        result = await self._fetch_with_retry_inner(endpoint, params)
        # 根据结果更新熔断器状态
        if isinstance(result, Success):
            _circuit_breaker.record_success()
        elif isinstance(result, Failure):
            error = result.failure()
            # 不可重试的客户端错误（401/403/404/422）不计入熔断
            if not (error.status_code and error.status_code in self.NON_RETRYABLE_STATUS_CODES):
                _circuit_breaker.record_failure()
        return result

    async def _fetch_with_retry_inner(
        self,
        endpoint: str,
        params: dict[str, Any],
    ) -> Result[dict[str, Any], TwitterClientError]:
        """实际执行带重试的 HTTP 请求（供 _fetch_with_retry 调用）。"""
        # 熔断器检查：OPEN 状态时快速失败
        if not _circuit_breaker.allow_request():
            status = _circuit_breaker.get_status()
            return Failure(
                TwitterClientError(
                    f"熔断器已触发: 连续 {status['failure_count']} 次失败，"
                    f"冷却 {status['recovery_timeout']:.0f} 秒后自动恢复"
                )
            )

        def on_success(
            response: httpx.Response,
        ) -> Result[dict[str, Any], TwitterClientError]:
            try:
                response_data = response.json()
                if not isinstance(response_data, dict):
                    logger.error(f"响应数据不是字典类型，而是 {type(response_data)}")
                    logger.error(f"响应内容: {str(response_data)[:500]}")
                    return Failure(
                        TwitterClientError(
                            f"响应格式错误: 期望 dict，实际 {type(response_data)}"
                        )
                    )
                return Success(_convert_twitterapi_response(response_data))
            except Exception as e:
                logger.error(f"响应处理失败: {e}")
                return Failure(TwitterClientError(f"响应处理失败: {e}"))

        try:
            return await self._request_with_retry(
                lambda: self._client.get(  # type: ignore[union-attr]
                    endpoint, params=params
                ),
                on_success,
                max_retries=self._max_retries,
                log_label="Twitter API",
            )
        except ValueError as e:
            # 保留抓取链路既有的局部 JSON 解析错误分支。
            logger.error(f"Twitter API 响应解析失败: {e}")
            return Failure(TwitterClientError(f"响应解析失败: {e}"))

    def _get_error_message(self, status_code: int) -> str:
        """获取状态码对应的错误消息。

        Args:
            status_code: HTTP 状态码

        Returns:
            str: 错误消息描述
        """
        error_messages = {
            400: "错误的请求",
            401: "未授权 - 请检查 TWITTER_API_KEY(X-API-Key)",
            403: "禁止访问",
            404: "资源未找到",
            422: "无法处理的实体",
            429: "请求过于频繁 - 请稍后重试",
            500: "服务器内部错误",
            502: "网关错误",
            503: "服务不可用",
            504: "网关超时",
        }
        return error_messages.get(status_code, f"未知错误 (状态码: {status_code})")
